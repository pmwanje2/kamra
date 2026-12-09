import { useEffect, useRef, useState } from "react"
import { call, serverError } from "../lib/api"
import { SERVICE_ROLE } from "../lib/brand"
import { useT } from "../lib/i18n"

const chips = {
  Open: ["Open", "bg-info-muted text-info-ink"],
  Consumed: ["Used", "bg-success-muted text-success-ink"],
  Settled: ["Expired", "bg-warning-muted text-warning-ink"],
  Voided: ["Voided", "bg-muted text-secondary-ink"],
} as const

interface Allowance {
  name: string
  element: string
  night_date: string
  valid_from_date?: string
  valid_to_date?: string
  consumption_date: string
  valid_until: string
  allocated_amount: number
  consumed_amount: number
  remaining_amount: number
  variance: number
  status: keyof typeof chips
  source_refs: string[]
}
interface Summary {
  currency: string
  rows: Allowance[]
  source_documents?: Record<string, string>
  total_allocated: number
  total_consumed: number
  total_remaining: number
  total_breakage: number
  holiday_precedence: boolean
  unmatched_ledger: { source_doctype: string | null; source_name: string | null; ledger_balance: number }[]
  ledger_tie: { in_sync: boolean; variance: number }
}
interface Change {
  night_date: string
  element: string
  amount: number
  previous_amount?: number
  requested_amount?: number
  backing_changed?: boolean
  lost_backing?: boolean
}
interface Diff {
  missing: Change[]
  adjusted: Change[]
  orphan: Change[]
  resolution?: (Change & { reason: "meal_period" | "room_budget" | "element_budget" })[]
  requires_approval: boolean
  preview_digest: string
}

export default function PackageAllowancesCard({ reservation, roles }: { reservation: string; roles: string[] }) {
  const { t, lang } = useT()
  const [summary, setSummary] = useState<Summary>()
  const [diff, setDiff] = useState<Diff>()
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)
  const [user, setUser] = useState("")
  const [pin, setPin] = useState("")
  const dialog = useRef<HTMLDialogElement>(null)
  const canApply = roles.some(role => role === "Hotel Admin" || role === "Revenue Manager")
  const canRead = canApply || roles.some(role => ["Front Desk", "Finance", "Night Auditor", SERVICE_ROLE, "Administrator", "System Manager"].includes(role))
  const [revision, setRevision] = useState(0)

  useEffect(() => {
    if (!canRead) return
    let current = true
    call<Summary>("kamra.packages.package_allowance_summary", { reservation }).then(data => {
      if (current) setSummary(data)
    }).catch(e => { if (current) setError(serverError(e)) })
    return () => { current = false }
  }, [reservation, revision, canRead])
  useEffect(() => { if (diff) dialog.current?.showModal?.() }, [diff])

  function close() {
    setDiff(undefined)
    setUser("")
    setPin("")
    setError("")
  }
  async function reconcile(mode: "preview" | "apply") {
    setBusy(true)
    setError("")
    try {
      const result = await call<Diff>("kamra.packages.reconcile_package_allowances", {
        reservation, mode, ...(mode === "apply" ? { preview_digest: diff?.preview_digest } : {}),
        ...(mode === "apply" && diff?.requires_approval
          ? { supervisor_user: user.trim(), supervisor_pin: pin } : {}),
      })
      if (mode === "preview") setDiff(result)
      else { close(); setRevision(value => value + 1) }
    } catch (e) {
      setError(serverError(e))
      setPin("")
      if (mode === "apply" && (e as { status?: number }).status === 409) {
        setUser("")
        try {
          setDiff(await call<Diff>("kamra.packages.reconcile_package_allowances", { reservation, mode: "preview" }))
        } catch (refreshError) {
          setDiff(undefined)
          setError(serverError(refreshError))
        }
      }
    }
    finally { setBusy(false) }
  }
  if (!canRead) return null
  if (!summary?.ledger_tie) return error ? <p role="alert">{error}</p> : null
  const money = new Intl.NumberFormat(lang, { style: "currency", currency: summary.currency })
  const budgetLimit = (row: Change) => t("Allowance capped at {amount} of {requested}", {
    amount: money.format(row.amount), requested: money.format(row.requested_amount ?? row.amount),
  })
  const badge = summary.ledger_tie.in_sync ? "bg-success-muted text-success-ink" : "bg-warning-muted text-warning-ink"
  return <section className="space-y-3 rounded-xl border border-line bg-surface p-4 text-sm">
    <header className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="font-semibold">{t("Package allowances")}</h2>
      <span className={`rounded px-2 py-1 ${badge}`}>{summary.ledger_tie.in_sync ? t("Ledger in sync")
        : t("Ledger variance") + " " + money.format(summary.ledger_tie.variance)}</span>
    </header>
    {summary.holiday_precedence && <p>{t("Holiday Package takes precedence over Meal Plan.")}</p>}
    <div className="overflow-x-auto"><table className="w-full text-start">
      <thead><tr>{["Element", "Night", "Usable dates", "Allocated", "Used", "Remaining balance", "Status", "POS check"].map(label =>
        <th key={label} className="p-1 text-start">{t(label)}</th>)}
        {!summary.ledger_tie.in_sync && <th className="p-1 text-start">{t("Ledger variance")}</th>}</tr></thead>
      <tbody>{summary.rows.map(row => <tr key={row.name} className="border-t border-line">
        <td>{row.element}</td><td>{row.night_date}</td>
        <td>{row.valid_from_date ?? row.consumption_date ?? row.night_date} – {row.valid_to_date ?? row.valid_until}</td>
        <td>{money.format(row.allocated_amount)}</td><td>{money.format(row.consumed_amount)}</td>
        <td>{money.format(row.remaining_amount)}</td>
        <td><span className={`rounded px-2 py-1 ${chips[row.status][1]}`}>{t(chips[row.status][0])}</span></td>
        <td>{row.source_refs.map(ref => {
          const doctype = summary.source_documents?.[ref]
          return doctype ? <a key={ref} className="me-2 underline"
            href={`/printview?${new URLSearchParams({ doctype, name: ref })}`}>{ref}</a>
            : <span className="me-2" key={ref}>{ref}</span>
        })}</td>
        {!summary.ledger_tie.in_sync && <td>{money.format(row.variance)}</td>}
      </tr>)}</tbody>
    </table></div>
    {!!summary.unmatched_ledger?.length && <div>
      <h3>{t("Unmatched ledger entries")}</h3>
      <ul>{summary.unmatched_ledger.map((entry, i) => <li key={i}>
        {entry.source_doctype} {entry.source_name} · {money.format(entry.ledger_balance)}
      </li>)}</ul>
    </div>}
    <dl className="flex flex-wrap gap-4">{([
      ["Allocated", summary.total_allocated], ["Used", summary.total_consumed],
      ["Remaining balance", summary.total_remaining], ["Breakage", summary.total_breakage],
    ] as const).map(([label, amount]) => <div key={label}><dt>{t(label)}</dt><dd>{money.format(amount)}</dd></div>)}</dl>
    {canApply && <button className="rounded border border-control px-3 py-1" disabled={busy} onClick={() => reconcile("preview")}>{t("Reconcile allowances")}</button>}
    {error && !diff && <p role="alert">{error}</p>}
    {diff && <dialog ref={dialog} role="dialog" aria-label={t("Reconcile allowances")}
      onCancel={event => { event.preventDefault(); if (!busy) close() }}
      className="m-auto max-h-[85vh] space-y-3 overflow-auto rounded-xl border border-line bg-surface p-5 text-ink">
      <h3 className="font-semibold">{t("Reconcile allowances")}</h3>
      {(["missing", "adjusted", "orphan"] as const).map(kind => diff[kind].length > 0 && <div key={kind}>
        <h4>{t({ missing: "Missing", adjusted: "Adjusted", orphan: "Orphan" }[kind])}</h4>
        <ul>{diff[kind].map((row, i) => <li key={i}>
          {row.night_date} · {row.element} · {kind === "adjusted" && money.format(row.previous_amount ?? 0) + " → "}
          {row.requested_amount === undefined ? money.format(row.amount) : budgetLimit(row)}
          {row.backing_changed && " · " + t("Confirm sale backing")}
          {row.lost_backing && " · " + t("Backing sale voided")}
        </li>)}</ul>
      </div>)}
      {!!diff.resolution?.length && <ul>{diff.resolution.map((row, i) => <li key={i}>
        {row.night_date} · {row.element} · {row.reason === "meal_period" ? t("Check meal period") : budgetLimit(row)}
      </li>)}</ul>}
      {!diff.missing.length && !diff.adjusted.length && !diff.orphan.length && !diff.resolution?.length && <p>{t("No changes")}</p>}
      {diff.requires_approval && <fieldset className="grid gap-2">
        <legend>{t("Past nights require a second approver.")}</legend>
        <label>{t("Manager")} <input className="border border-control" value={user} onChange={e => setUser(e.target.value)} /></label>
        <label>{t("Manager PIN")} <input className="border border-control" type="password" autoComplete="off" inputMode="numeric" value={pin} onChange={e => setPin(e.target.value)} /></label>
      </fieldset>}
      {error && <p role="alert">{error}</p>}
      <div className="flex gap-4"><button disabled={busy} onClick={close}>{t("Cancel")}</button>
        <button disabled={busy || (!diff.missing.length && !diff.adjusted.length) || (diff.requires_approval && (!user.trim() || !pin))}
          onClick={() => reconcile("apply")}>{t("Confirm")}</button></div>
    </dialog>}
  </section>
}
