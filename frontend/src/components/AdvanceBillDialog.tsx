import { useEffect, useId, useRef, useState } from "react"
import { CalendarClock, Info, Loader2, X } from "lucide-react"
import {
  advanceBillPreview,
  forceAdvanceBill,
  type AdvanceBillPreview,
} from "../lib/api"
import { useCashierAuth } from "../lib/cashierAuth"
import { useT } from "../lib/i18n"
import { ensureDictionary } from "../lib/locales"
import { fmtMoney, type MoneyContext } from "../lib/money"
import { serverError } from "../lib/resource"
import { Button } from "./ui/button"

type ScopeMode = "tonight" | "count" | "entire"

export default function AdvanceBillDialog({
  reservation,
  property,
  money,
  onClose,
  onPosted,
}: {
  reservation: string
  property?: string
  money?: MoneyContext | null
  onClose: () => void
  onPosted: (result: { folio: string; nights_posted: string[]; amount: number; balance: number }) => void
}) {
  const { lang, t } = useT()
  const [, setDictTick] = useState(0)
  useEffect(() => {
    let live = true
    const bump = () => {
      if (live) setDictTick((n) => n + 1)
    }
    window.addEventListener("kamra:lang", bump)
    if (lang !== "en") {
      void ensureDictionary(lang).then(bump, () => {})
    }
    return () => {
      live = false
      window.removeEventListener("kamra:lang", bump)
    }
  }, [lang])
  const titleId = useId()
  const descId = useId()
  const headingRef = useRef<HTMLHeadingElement>(null)
  const previewSeq = useRef(0)

  const { ensureUnlocked, status: pinStatus } = useCashierAuth(property)
  // Default scope = Tonight (D5: never one-click entire stay)
  const [scope, setScope] = useState<ScopeMode>("tonight")
  const [count, setCount] = useState("1")
  const [stayNights, setStayNights] = useState<number | null>(null)
  const [preview, setPreview] = useState<AdvanceBillPreview | null>(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [pin, setPin] = useState("")

  const maxNights = Math.max(
    1,
    stayNights ?? (typeof preview?.stay_nights === "number" && preview.stay_nights > 0 ? preview.stay_nights : 30),
  )
  const parsedCount = Math.min(maxNights, Math.max(1, Math.floor(Number(count) || 1)))
  const nightsArg = scope === "count" ? String(parsedCount) : scope

  // Move focus into dialog on open and return focus to trigger on close
  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null
    headingRef.current?.focus()
    return () => {
      setPin("")
      previous?.focus?.()
    }
  }, [])

  // Close on Escape when idle
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !busy) {
        setPin("")
        onClose()
      }
    }
    document.addEventListener("keydown", onKey)
    return () => document.removeEventListener("keydown", onKey)
  }, [busy, onClose])

  // Fetch preview whenever reservation or selected scope changes; ignore out-of-order replies
  useEffect(() => {
    const seq = ++previewSeq.current
    setLoading(true)
    setError(null)
    setPreview(null)
    setPin("")
    advanceBillPreview(reservation, nightsArg)
      .then((res) => {
        if (seq !== previewSeq.current) return
        setPreview(res)
        if (typeof res.stay_nights === "number" && res.stay_nights > 0) {
          setStayNights(res.stay_nights)
        }
      })
      .catch((e) => {
        if (seq !== previewSeq.current) return
        setError(serverError(e))
      })
      .finally(() => {
        if (seq === previewSeq.current) setLoading(false)
      })
    return () => {
      previewSeq.current++
    }
  }, [reservation, nightsArg])

  const needsPinInput = Boolean(preview?.require_cashier_pin && !pinStatus?.unlocked)
  const hasNights = Boolean(preview && preview.nights.length > 0)
  const canConfirm = !loading && !busy && hasNights && (!needsPinInput || Boolean(pin.trim()))

  const fmt = (n: number) => fmtMoney(n, money ?? undefined)

  async function confirm() {
    if (!canConfirm || !preview) return
    const enteredPin = pin.trim()
    setPin("")
    setBusy(true)
    setError(null)
    try {
      if (preview.require_cashier_pin && !enteredPin) {
        await ensureUnlocked()
      }
      const res = await forceAdvanceBill(reservation, nightsArg, enteredPin || undefined)
      onPosted(res)
    } catch (e) {
      setError(serverError(e))
    } finally {
      setPin("")
      setBusy(false)
    }
  }

  function handleClose() {
    if (busy) return
    setPin("")
    onClose()
  }

  return (
    <div
      data-testid="advance-bill-dialog"
      className="fixed inset-0 z-[60] flex items-end justify-center sm:items-center print:hidden"
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      aria-describedby={descId}
    >
      <div className="absolute inset-0 bg-scrim/60" onClick={handleClose} aria-hidden />
      <div className="relative max-h-dvh w-full max-w-lg overflow-y-auto rounded-t-2xl border border-line bg-surface text-ink shadow-2xl sm:rounded-2xl">
        <header className="flex items-start justify-between gap-3 border-b border-line px-5 py-4">
          <div className="min-w-0 flex-1">
            <h2
              id={titleId}
              ref={headingRef}
              tabIndex={-1}
              className="flex items-center gap-2 text-lg font-semibold focus:outline-none"
            >
              <CalendarClock className="size-5 shrink-0 text-accent-ink" aria-hidden />
              <span>{t("Advance bill")}</span>
            </h2>
            <p id={descId} className="mt-0.5 text-xs text-muted-ink">
              {t("Choose which nights to bill ahead of night audit.")}
            </p>
          </div>
          <button
            type="button"
            disabled={busy}
            aria-label={t("Close")}
            onClick={handleClose}
            className="grid min-h-11 min-w-11 shrink-0 place-items-center rounded-lg text-secondary-ink hover:bg-subtle disabled:opacity-50"
          >
            <X className="size-4" aria-hidden />
          </button>
        </header>

        <div className="space-y-4 px-5 py-4">
          <fieldset className="space-y-2" disabled={busy}>
            <legend className="sr-only">{t("Nights to bill")}</legend>
            <label className="flex min-h-11 cursor-pointer items-center gap-3 rounded-xl border border-line px-3 py-2 text-sm hover:border-accent-control">
              <input
                type="radio"
                name="advance-bill-scope"
                value="tonight"
                checked={scope === "tonight"}
                onChange={() => setScope("tonight")}
                className="size-4 accent-focus"
              />
              <span className="font-medium">{t("Tonight")}</span>
            </label>

            <div className="flex min-h-11 flex-wrap items-center gap-3 rounded-xl border border-line px-3 py-2 text-sm hover:border-accent-control">
              <label className="flex min-h-9 cursor-pointer items-center gap-3">
                <input
                  type="radio"
                  name="advance-bill-scope"
                  value="count"
                  checked={scope === "count"}
                  onChange={() => setScope("count")}
                  className="size-4 accent-focus"
                />
                <span className="font-medium">{t("Nights to charge")}</span>
              </label>
              <input
                type="number"
                min={1}
                max={maxNights}
                step={1}
                inputMode="numeric"
                aria-label={t("Nights to bill")}
                value={count}
                onFocus={() => setScope("count")}
                onChange={(e) => {
                  setScope("count")
                  setCount(e.target.value)
                }}
                className="min-h-11 w-24 rounded-lg border border-control bg-surface px-3 py-1.5 text-sm tabular-nums focus:outline-2 focus:outline-offset-1 focus:outline-focus sm:min-h-9"
              />
            </div>

            <label className="flex min-h-11 cursor-pointer items-center gap-3 rounded-xl border border-line px-3 py-2 text-sm hover:border-accent-control">
              <input
                type="radio"
                name="advance-bill-scope"
                value="entire"
                checked={scope === "entire"}
                onChange={() => setScope("entire")}
                className="size-4 accent-focus"
              />
              <span className="font-medium">{t("Entire stay")}</span>
            </label>
          </fieldset>

          <div aria-live="polite" className="space-y-3">
            {loading && (
              <p className="flex items-center gap-2 text-sm text-muted-ink">
                <Loader2 className="size-4 animate-spin" aria-hidden />
                <span>{t("Loading preview…")}</span>
              </p>
            )}

            {error && (
              <p role="alert" className="rounded-xl border border-danger-line bg-danger-subtle px-3 py-2 text-sm text-danger-ink">
                {error}
              </p>
            )}

            {!loading && preview && (
              <div className="space-y-3 rounded-xl border border-line bg-canvas p-3 text-sm">
                {preview.nights.length === 0 ? (
                  <p className="text-secondary-ink">{t("All nights in this selection are already billed.")}</p>
                ) : (
                  <>
                    <div className="space-y-1.5">
                      <p className="text-xs font-semibold uppercase tracking-wider text-muted-ink">
                        {t("Nights to bill")}
                      </p>
                      <ul className="divide-y divide-line-subtle rounded-lg border border-line bg-surface">
                        {preview.night_details.map((night) => (
                          <li key={night.date} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
                            <div className="min-w-0">
                              <span className="font-medium tabular-nums">{night.date}</span>
                              {night.folio && !night.redacted && (
                                <span className="ms-2 text-xs text-muted-ink">
                                  {night.folio}
                                  {night.payee ? ` · ${night.payee}` : ""}
                                </span>
                              )}
                            </div>
                            {night.total != null && !night.redacted ? (
                              <span dir="ltr" className="inline-block shrink-0 font-medium tabular-nums">
                                {fmt(night.total)}
                              </span>
                            ) : (
                              <span className="text-xs text-muted-ink">{t("Restricted")}</span>
                            )}
                          </li>
                        ))}
                      </ul>
                    </div>

                    {preview.target_folios.length > 0 && (
                      <div className="space-y-1 text-xs text-secondary-ink">
                        <p className="font-semibold uppercase tracking-wider text-muted-ink">{t("Target folio")}</p>
                        {preview.target_folios.map((tf, idx) => (
                          <div key={tf.folio ?? idx} className="flex flex-wrap items-center justify-between gap-2">
                            <span>
                              {tf.redacted
                                ? t("Restricted folio")
                                : [tf.folio || t(tf.folio_type || "Guest"), tf.payee].filter(Boolean).join(" · ")}
                            </span>
                            {tf.amount != null && !tf.redacted && (
                              <span dir="ltr" className="inline-block font-medium tabular-nums">
                                {fmt(tf.amount)}
                              </span>
                            )}
                          </div>
                        ))}
                      </div>
                    )}

                    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line pt-2 font-semibold">
                      <span>{t("Estimated total")}</span>
                      {preview.estimated_amount != null && !preview.redacted ? (
                        <span dir="ltr" className="inline-block tabular-nums">
                          {fmt(preview.estimated_amount)}
                        </span>
                      ) : (
                        <span className="text-xs font-normal text-muted-ink">{t("Restricted")}</span>
                      )}
                    </div>
                  </>
                )}

                {preview.already_posted.length > 0 && (
                  <p className="text-xs text-muted-ink">
                    {t("Already billed")}: {preview.already_posted.join(", ")}
                  </p>
                )}
              </div>
            )}
          </div>

          <p className="flex items-start gap-2 rounded-xl border border-info-line bg-info-subtle px-3 py-2 text-xs text-info-ink">
            <Info className="mt-0.5 size-4 shrink-0" aria-hidden />
            <span>{t("If the stay is shortened later, unused nights are credited.")}</span>
          </p>

          {needsPinInput && hasNights && (
            <label className="block space-y-1 text-sm">
              <span className="text-xs font-medium text-secondary-ink">{t("Cashier PIN")}</span>
              <input
                type="password"
                inputMode="numeric"
                autoComplete="off"
                aria-label={t("Cashier PIN")}
                value={pin}
                onChange={(e) => setPin(e.target.value.replace(/\D/g, "").slice(0, 8))}
                placeholder={t("Cashier PIN")}
                className="min-h-11 w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-focus sm:min-h-9"
              />
            </label>
          )}
        </div>

        <footer className="flex flex-wrap items-center justify-end gap-2 border-t border-line bg-canvas px-5 py-3">
          <Button variant="outline" className="min-h-11 sm:min-h-9" disabled={busy} onClick={handleClose}>
            {t("Cancel")}
          </Button>
          <Button className="min-h-11 sm:min-h-9" disabled={!canConfirm} onClick={() => void confirm()}>
            {preview && preview.nights.length > 0 && preview.estimated_amount != null && !preview.redacted
              ? t("Advance bill {amt}", { amt: fmt(preview.estimated_amount) })
              : t("Confirm advance bill")}
          </Button>
        </footer>
      </div>
    </div>
  )
}
