/*  Allowances to approve: read and audit log of bill allowance requests
    (waiting, approved, and rejected). A second manager approves or rejects
    here; the server says per request whether that takes their PIN. Where an
    approval workflow is active, the central Approvals Inbox decides too. */

import { useCallback, useEffect, useState } from "react"
import { Link } from "react-router-dom"
import { ExternalLink, ShieldCheck } from "lucide-react"
import { call, getCurrentProperty } from "../lib/api"
import { serverError } from "../lib/resource"
import { fmtMoney, useLocale } from "../lib/money"
import { useT, t as translate } from "../lib/i18n"
import { Button } from "../components/ui/button"

interface RefundRow {
  name: string
  folio: string
  currency: string
  amount: number
  workflow_state: string
  supervisor_user: string
  actions: string[]
}

function RefundCard({ row, onDecided }: { row: RefundRow; onDecided: (error?: string) => void }) {
  const { t } = useT()
  const [pin, setPin] = useState("")
  const [busy, setBusy] = useState(false)
  async function decide(action: string) {
    setBusy(true)
    let decisionError: string | undefined
    try {
      if (action === "Approve Refund") {
        await call("kamra.api.approve_folio_refund", { payment_entry: row.name, supervisor_user: row.supervisor_user, pin_secret: pin })
      } else {
        await call("kamra.api.decide_folio_refund", { payment_entry: row.name, action })
      }
    } catch (e) {
      decisionError = serverError(e)
    } finally {
      setPin("")
      setBusy(false)
      onDecided(decisionError)
    }
  }
  return <article className="space-y-2 rounded-xl border border-line bg-surface p-4">
    <strong>{row.name} · {fmtMoney(row.amount, row.currency)}</strong>
    <p>{t(row.workflow_state)} · <Link className="text-accent-ink underline" to={`/billing/${encodeURIComponent(row.folio)}`}>{row.folio}</Link></p>
    {row.actions.includes("Approve Refund") && <label>{t("Supervisor PIN")}
      <input type="password" autoComplete="off" value={pin} onChange={e => setPin(e.target.value)} />
    </label>}
    {row.actions.map(action => <Button key={action} disabled={busy || (action === "Approve Refund" && !pin)}
      onClick={() => void decide(action)}>{action === "Approve Refund" ? t("Approve refund") : t(action)}</Button>)}
  </article>
}

interface AllowanceRow {
  name: string
  serial: string | null
  folio: string
  amount: number
  reason: string
  status: "Pending" | "Approved" | "Rejected"
  requested_by: string
  requested_on: string
  channel: string | null
  decided_by: string | null
  decided_by_name?: string | null
  decided_by_title?: string | null
  decided_on: string | null
  decision_note: string | null
  guest_name: string | null
  room: string | null
  folio_status: string | null
  bill_to_name: string | null
  has_workflow?: boolean
  pin_required?: boolean
  pin_reason?: string | null
  self_requested?: boolean
  can_decide_row?: boolean
}

const inputCls =
  "min-h-[44px] rounded-lg border border-control bg-surface px-2.5 py-1.5 text-sm sm:min-h-[34px] " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-focus"
const actionCls = "min-h-[44px] sm:min-h-[34px]"

const TABS = ["Pending", "Approved", "Rejected"] as const

const STATUS_BADGE: Record<(typeof TABS)[number], string> = {
  Pending: "border-warning-line bg-warning-subtle text-warning-ink",
  Approved: "border-success-line bg-success-subtle text-success-ink",
  Rejected: "border-danger-line bg-danger-subtle text-danger-ink",
}

function approvalsInboxUrl(): string {
  const custom =
    typeof window !== "undefined"
      ? (window as Window & { kamra_approvals_inbox_url?: string }).kamra_approvals_inbox_url
      : undefined
  return custom && custom.startsWith("/") ? custom : "/app/workflow-action"
}

function openApprovalsInbox() {
  if (typeof window !== "undefined") {
    window.location.assign(approvalsInboxUrl())
  }
}

export default function AllowanceApprovals() {
  const { t } = useT()
  useLocale()
  const property = getCurrentProperty()
  const [tab, setTab] = useState<(typeof TABS)[number]>("Pending")
  const [refunds, setRefunds] = useState<RefundRow[]>([])
  const [revision, refresh] = useState(0)
  const [decisionError, setDecisionError] = useState<string>()
  const [rows, setRows] = useState<AllowanceRow[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [canDecide, setCanDecide] = useState(false)
  const [hasWorkflow, setHasWorkflow] = useState<boolean>()
  const [cashierPin, setCashierPin] = useState(false)
  const [busy, setBusy] = useState(false)
  const [confirmPinFor, setConfirmPinFor] = useState<string | null>(null)
  const [pin, setPin] = useState("")
  const [rejecting, setRejecting] = useState<string | null>(null)
  const [note, setNote] = useState("")

  const label: Record<(typeof TABS)[number], string> = {
    Pending: t("Waiting"),
    Approved: t("Approved"),
    Rejected: t("Rejected"),
  }

  const load = useCallback(() => {
    let active = true
    setRows(null)
    setRefunds([])
    setError(null)
    call<{
      requests: AllowanceRow[]
      refunds?: RefundRow[]
      can_decide: boolean
      has_workflow?: boolean
      require_cashier_pin?: boolean
    }>("kamra.api.allowance_requests", {
      property,
      status: tab,
    })
      .then((r) => {
        if (!active) return
        setRows(r.requests ?? [])
        setRefunds(r.refunds ?? [])
        setCanDecide(Boolean(r.can_decide))
        setHasWorkflow(r.has_workflow ?? true)
        setCashierPin(Boolean(r.require_cashier_pin))
      })
      .catch((e) => {
        if (active) setError(serverError(e))
      })
    return () => {
      active = false
    }
  }, [property, tab, revision])

  useEffect(load, [load])

  function closePrompts() {
    setConfirmPinFor(null)
    setRejecting(null)
    setNote("")
    setPin("")
  }

  async function decide(name: string, params: { approve: 0 | 1; note?: string; pin?: string }) {
    setBusy(true)
    let message: string | undefined
    try {
      await call("kamra.api.decide_allowance", { allowance_request: name, ...params })
      closePrompts()
    } catch (e) {
      message = serverError(e)
      setPin("")
    } finally {
      setBusy(false)
      setDecisionError(message)
      refresh((n) => n + 1)
    }
  }

  return (
    <div className="w-full max-w-3xl space-y-4 text-start">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <p className="text-[10px] font-semibold uppercase tracking-[0.14em] text-muted-ink">
            {t("Billing")}
          </p>
          <h1 className="text-2xl font-semibold text-ink">
            {t("Approvals")}
          </h1>
          <p className="mt-1 text-sm text-secondary-ink">
            {t("Nothing is taken off a bill until a manager approves it. A rejection is kept with who and why.")}
          </p>
        </div>
      </div>

      {hasWorkflow !== undefined && (
        <div className="flex items-start gap-2.5 rounded-xl border border-accent-line border-s-4 border-s-accent-control bg-accent-subtle p-3.5 text-sm text-secondary-ink">
          <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-accent-ink" aria-hidden="true" />
          <p className="min-w-0 leading-relaxed">
            {hasWorkflow
              ? t("Back-office allowance decisions are handled in Approvals Inbox under four-eyes approval controls. Floor overrides within the property limit require a second authorized manager's PIN.")
              : t("Managers approve or reject allowances here or on the guest's bill. Nobody approves their own request.")}
          </p>
        </div>
      )}

      <div className="flex flex-wrap gap-2" role="tablist" aria-label={t("Approvals")}>
        {TABS.map((k) => (
          <button
            key={k}
            type="button"
            role="tab"
            aria-selected={tab === k}
            onClick={() => setTab(k)}
            className={`min-h-[44px] rounded-full border px-4 py-1.5 text-xs font-medium transition-colors sm:min-h-[36px] ${
              tab === k
                ? "border-accent-control bg-accent-subtle text-accent-ink"
                : "border-line bg-surface text-secondary-ink hover:bg-subtle"
            }`}
          >
            {label[k]}
          </button>
        ))}
      </div>

      {(error || decisionError) && (
        <p role="alert" className="rounded-lg border border-danger-line bg-danger-subtle px-3 py-2 text-sm text-danger-ink">
          {translate(error || decisionError || "")}
        </p>
      )}

      {!rows && !error && (
        <p className="py-6 text-center text-sm text-muted-ink">{t("Loading…")}</p>
      )}

      {refunds.length > 0 && <section className="space-y-3"><h2>{t("Refund requests")}</h2>
        {refunds.map(row => <RefundCard key={row.name} row={row} onDecided={message => { setDecisionError(message); refresh(n => n + 1) }} />)}
      </section>}
      {rows && rows.length === 0 && refunds.length === 0 && (
        <p className="rounded-xl border border-dashed border-line bg-surface py-8 text-center text-sm text-muted-ink">
          {t("Nothing here.")}
        </p>
      )}

      {rows && rows.length > 0 && (
        <div className="space-y-3">
          {rows.map((r) => {
            const rowHasWorkflow = r.has_workflow ?? hasWorkflow ?? true
            const isSelf = Boolean(r.self_requested)
            const rowCanDecide = r.can_decide_row ?? (canDecide && !isSelf)
            const needsPin = r.pin_required ?? !rowHasWorkflow
            // under a workflow, a decision that needs a PIN stays in the inbox
            const decidesHere = rowCanDecide && !(rowHasWorkflow && needsPin)
            const rejectNeedsPin = cashierPin && !rowHasWorkflow
            const prompting = confirmPinFor === r.name || rejecting === r.name
            const status = r.folio_status === "Closed"
              ? t("This bill is settled now. Reject it and pass the allowance on an open bill.")
              : rowHasWorkflow
                ? t("Pending workflow approval")
                : isSelf ? null : t("Waiting for a manager's approval")
            return (
            <article
              key={r.name}
              className="rounded-xl border border-line bg-surface p-4 shadow-xs"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex min-w-0 flex-wrap items-baseline gap-x-2.5 gap-y-1">
                  <span className="text-base font-semibold tabular-nums text-ink">
                    {fmtMoney(r.amount)}
                  </span>
                  <span
                    className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium ${STATUS_BADGE[r.status]}`}
                  >
                    {label[r.status]}
                  </span>
                </div>
                <Link
                  to={`/billing/${encodeURIComponent(r.folio)}`}
                  className="max-w-full truncate text-xs font-medium text-accent-ink hover:underline"
                >
                  {[r.room, r.bill_to_name || r.guest_name, r.folio].filter(Boolean).join(" · ")}
                </Link>
              </div>

              <p className="mt-1.5 break-words text-sm text-ink">{r.reason}</p>

              <p className="mt-1.5 text-xs text-muted-ink">
                {t("Asked by {who} on {when}", {
                  who: r.requested_by,
                  when: String(r.requested_on || "").slice(0, 16),
                })}
                {r.channel && r.channel !== "Desk" ? ` · ${r.channel}` : ""}
              </p>

              {r.status !== "Pending" && (
                <div className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 border-t border-line-subtle pt-2 text-xs text-secondary-ink">
                  <span>
                    {r.status === "Approved"
                      ? r.decided_by
                        ? t("Approved by {who}", {
                            who: [
                              r.decided_by_name || r.decided_by,
                              r.decided_by_title && translate(r.decided_by_title),
                            ]
                              .filter(Boolean)
                              .join(", "),
                          })
                        : t("Posted without approval")
                      : t("Rejected by {who}: {why}", {
                          who: r.decided_by_name || r.decided_by || "",
                          why: r.decision_note || "",
                        })}
                  </span>
                  {r.serial && (
                    <>
                      <span aria-hidden="true">·</span>
                      <span className="font-mono text-secondary-ink">{r.serial}</span>
                      <span aria-hidden="true">·</span>
                      <Link
                        to={`/allowance-voucher/${encodeURIComponent(r.serial)}`}
                        className="font-medium text-accent-ink hover:underline"
                      >
                        {t("Print voucher")}
                      </Link>
                    </>
                  )}
                </div>
              )}

              {r.status === "Pending" && (
                <div className="mt-3 space-y-2.5 border-t border-line-subtle pt-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="min-w-0 space-y-0.5 text-xs text-muted-ink">
                      {status && <p>{status}</p>}
                      {isSelf && <p>{t("You requested this allowance; another manager must approve it.")}</p>}
                    </div>
                    <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto">
                      {rowHasWorkflow && (
                        <Button
                          type="button"
                          variant="outline"
                          onClick={openApprovalsInbox}
                          className="min-h-[44px] w-full justify-center gap-1.5 sm:min-h-[34px] sm:w-auto"
                        >
                          <ExternalLink className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                          <span>{t("Open in Approvals Inbox")}</span>
                        </Button>
                      )}
                      {decidesHere && !prompting && (
                        <>
                          <Button
                            type="button"
                            className={actionCls}
                            disabled={busy || r.folio_status === "Closed"}
                            onClick={() => {
                              closePrompts()
                              if (needsPin) setConfirmPinFor(r.name)
                              else void decide(r.name, { approve: 1 })
                            }}
                          >
                            {t("Approve")}
                          </Button>
                          <Button
                            type="button"
                            variant="ghost"
                            className={actionCls}
                            disabled={busy}
                            onClick={() => {
                              closePrompts()
                              setRejecting(r.name)
                            }}
                          >
                            {t("Reject")}
                          </Button>
                        </>
                      )}
                    </div>
                  </div>
                  {decidesHere && confirmPinFor === r.name && (
                    <div className="flex flex-wrap items-center gap-2">
                      {r.pin_reason === "doa_cap" && (
                        <p className="w-full text-xs text-secondary-ink">
                          {t("Above the no-PIN limit — enter your PIN to approve.")}
                        </p>
                      )}
                      <input
                        autoFocus
                        className={`${inputCls} w-28`}
                        type="password"
                        inputMode="numeric"
                        autoComplete="off"
                        value={pin}
                        onChange={(e) => setPin(e.target.value.replace(/\D/g, "").slice(0, 8))}
                        placeholder={t("Your PIN")}
                        aria-label={t("Your PIN")}
                      />
                      <Button
                        type="button"
                        className={actionCls}
                        disabled={busy || !pin || r.folio_status === "Closed"}
                        onClick={() => void decide(r.name, { approve: 1, pin })}
                      >
                        {t("Approve")}
                      </Button>
                      <Button type="button" variant="ghost" className={actionCls} disabled={busy} onClick={closePrompts}>
                        {t("Cancel")}
                      </Button>
                    </div>
                  )}
                  {decidesHere && rejecting === r.name && (
                    <div className="flex flex-wrap items-center gap-2">
                      <input
                        autoFocus
                        className={`${inputCls} min-w-48 flex-1`}
                        value={note}
                        onChange={(e) => setNote(e.target.value)}
                        placeholder={t("Why it is rejected (required)")}
                        aria-label={t("Why it is rejected (required)")}
                      />
                      {rejectNeedsPin && (
                        <input
                          className={`${inputCls} w-28`}
                          type="password"
                          inputMode="numeric"
                          autoComplete="off"
                          value={pin}
                          onChange={(e) => setPin(e.target.value.replace(/\D/g, "").slice(0, 8))}
                          placeholder={t("Your PIN")}
                          aria-label={t("Your PIN")}
                        />
                      )}
                      <Button
                        type="button"
                        variant="outline"
                        className={actionCls}
                        disabled={busy || !note.trim() || (rejectNeedsPin && !pin)}
                        onClick={() => void decide(r.name, { approve: 0, note: note.trim(), ...(rejectNeedsPin && { pin }) })}
                      >
                        {t("Reject")}
                      </Button>
                      <Button type="button" variant="ghost" className={actionCls} disabled={busy} onClick={closePrompts}>
                        {t("Cancel")}
                      </Button>
                    </div>
                  )}
                </div>
              )}
            </article>
            )
          })}
        </div>
      )}
    </div>
  )
}
