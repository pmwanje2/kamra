import { useEffect, useState } from "react"
import { Link } from "react-router-dom"
import { call } from "../lib/api"
import { serverError } from "../lib/resource"
import type { Row } from "../lib/resource"
import { Button } from "./ui/button"
import { fmtMoney, useLocale } from "../lib/money"
import { useT, t as translate } from "../lib/i18n"


/** Cancel a stay the right way: see what it costs, say why, get a
 * cancellation number the guest can keep. Lives in the reservation
 * drawer - the status field itself refuses direct flips to Cancelled. */

interface Preview {
  days_before_arrival: number
  free_cancel_days: number
  inside_window: boolean
  fee_basis: string
  estimated_fee: number
  hold_release?: boolean
  hold_release_fee_policy?: string
}

export default function CancelPanel({ row, reload, property }: { row: Row; reload: () => void; property?: string }) {
  const { t } = useT()
  const [open, setOpen] = useState(false)
  const [preview, setPreview] = useState<Preview | null>(null)
  // the hotel's Cancellation Reason codes; the first is the default
  const loc = useLocale(property)
  const fmt = (n: number) => property && !loc.currency ? "—" : fmtMoney(n, loc)
  const reasons = loc.cancellation_reasons ?? []
  const [picked, setReason] = useState("")
  const reason = picked || reasons[0]?.value || ""
  const [note, setNote] = useState("")
  const [waive, setWaive] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [done, setDone] = useState<{ cancellation_number: string; fee: number } | null>(null)

  useEffect(() => {
    if (open && !preview)
      call<Preview>("kamra.api.cancellation_preview", {
        reservation: row.name,
      })
        .then(setPreview)
        .catch((e) => setError(serverError(e)))
  }, [open, preview, row.name])

  const isHold = row.status === "Held" || row.status === "Pending Payment"
  if (row.status !== "Confirmed" && !isHold && !done) return null

  if (done)
    return (
      <div className="rounded-xl border border-success-line bg-success-subtle px-4 py-3 text-sm text-success-ink">
        <p className="font-semibold">
          {isHold
            ? t("Hold released - {n}", { n: done.cancellation_number })
            : t("Cancelled - {n}", { n: done.cancellation_number })}
        </p>
        <p className="mt-0.5">
          {done.fee > 0
            ? t("Cancellation fee {amount} posted to the folio.", {
                amount: fmt(done.fee),
              })
            : isHold
              ? t("No charge.")
              : t("No fee applied.")}{" "}
          {t("Give the guest the cancellation number.")}
        </p>
        <Link
          to={`/cancelled/${encodeURIComponent(String(row.name))}`}
          className="mt-1.5 inline-block font-medium text-success-ink underline"
        >
          {t("Print / share the confirmation letter")}
        </Link>
      </div>
    )

  return (
    <div className="border-t border-line pt-4">
      {!open ? (
        <Button variant="outline" onClick={() => setOpen(true)}>
          {isHold ? t("Release hold") : t("Cancel this stay…")}
        </Button>
      ) : (
        <div className="space-y-3">
          {preview && (
            <p className="rounded-lg bg-canvas px-3 py-2 text-sm text-secondary-ink">
              {isHold && (!preview.inside_window || preview.fee_basis === "None") ? (
                t("No charge - releasing this hold returns the room to inventory.")
              ) : (
                <>
                  {t("{n} day{s} before arrival.", {
                    n: preview.days_before_arrival,
                    s: preview.days_before_arrival === 1 ? "" : "s",
                  })}{" "}
                  {preview.inside_window && preview.fee_basis !== "None" ? (
                    <>
                      {t("Inside the {days}-day window - the {basis} ({amount}) will be charged.", {
                        days: preview.free_cancel_days,
                        basis: preview.fee_basis.toLowerCase(),
                        amount: fmt(preview.estimated_fee),
                      })}
                    </>
                  ) : (
                    t("Outside the fee window - cancellation is free.")
                  )}
                </>
              )}
            </p>
          )}
          <label className="block">
            <span className="mb-1 block text-sm font-medium text-secondary-ink">
              {t("Reason")}
            </span>
            <select
              className="w-full rounded-lg border border-control bg-surface px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-focus"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
            >
              {reasons.map((r) => (
                <option key={r.value} value={r.value}>{t(r.label)}</option>
              ))}
            </select>
          </label>
          <textarea
            className="w-full rounded-lg border border-control bg-surface px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-focus"
            placeholder={t("Anything worth remembering (optional)")}
            value={note}
            onChange={(e) => setNote(e.target.value)}
          />
          {preview?.inside_window && preview.fee_basis !== "None" && (
            <label className="flex items-center gap-2 text-sm text-secondary-ink">
              <input
                type="checkbox"
                className="size-4 accent-focus"
                checked={waive}
                onChange={(e) => setWaive(e.target.checked)}
              />
              {t("Waive the fee (logged - manager's call)")}
            </label>
          )}
          <div className="flex items-center gap-2">
            <Button
              disabled={busy || (!!property && !loc.currency)}
              onClick={async () => {
                setBusy(true)
                setError(null)
                try {
                  const out = await call<{
                    cancellation_number: string
                    fee: number
                  }>("kamra.api.cancel_reservation", {
                    reservation: row.name,
                    reason,
                    note: note || undefined,
                    waive_fee: waive ? 1 : 0,
                  })
                  setDone(out)
                  reload()
                } catch (e) {
                  setError(serverError(e))
                } finally {
                  setBusy(false)
                }
              }}
            >
              {busy
                ? isHold
                  ? t("Releasing…")
                  : t("Cancelling…")
                : isHold
                  ? t("Release hold")
                  : t("Confirm cancellation")}
            </Button>
            <Button variant="ghost" onClick={() => setOpen(false)}>
              {isHold ? t("Keep the hold") : t("Keep the booking")}
            </Button>
          </div>
          {error && <p className="text-xs text-danger-text">{translate(error)}</p>}
        </div>
      )}
    </div>
  )
}
