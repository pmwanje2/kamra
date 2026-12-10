import { useEffect, useState } from "react"
import { AlertCircle, ExternalLink, Info, ShieldAlert, TriangleAlert } from "lucide-react"
import { Link } from "react-router-dom"
import type { BilledNightBlock, BilledNightsPlan } from "../lib/api"
import { uiDateLocale, useT } from "../lib/i18n"
import { ensureDictionary } from "../lib/locales"
import { fmtMoney, type MoneyContext } from "../lib/money"
import { cn } from "../lib/utils"

export function stayWindowRefusalCode(err: unknown): string | null {
  const { body } = (err ?? {}) as { body?: string }
  if (typeof body === "string" && body) {
    try {
      const parsed = JSON.parse(body) as { refusal?: { code?: string } }
      if (typeof parsed?.refusal?.code === "string" && parsed.refusal.code.startsWith("KMR-STAY-")) {
        return parsed.refusal.code
      }
    } catch {
      /* ignore non-JSON body */
    }
  }
  const msg = err instanceof Error ? err.message : String(err ?? "")
  const m = msg.match(/\b(KMR-STAY-\d{3})\b/)
  return m ? m[1] : null
}

export interface BilledNightsPreviewProps {
  plan: BilledNightsPlan
  money?: MoneyContext | null
  currency?: string | null
  context: "amend" | "tape" | "group" | "checkout" | "folio"
  reservation?: string
  onOpenCheckOut?: () => void
  onNavigate?: () => void
  folioHref?: (folio: string) => string
  compact?: boolean
}

function formatNightLabel(iso: string, localeHint?: string | null): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso)
  if (!m) return iso
  try {
    const dt = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])))
    return new Intl.DateTimeFormat(uiDateLocale(localeHint || undefined), {
      weekday: "short",
      day: "numeric",
      month: "short",
      timeZone: "UTC",
    }).format(dt)
  } catch {
    return iso
  }
}

function payeeFolioLabel(payee: string | undefined, t: (s: string) => string): string {
  if (!payee || payee === "Guest") return t("Guest folio")
  if (payee === "Company") return t("Company folio")
  if (payee === "Group") return t("Group folio")
  if (payee === "Travel Agent") return t("Travel agent folio")
  return payee
}

function blockExplanation(
  b: BilledNightBlock,
  t: (s: string, vars?: Record<string, string | number>) => string,
  fmtAmt: (n: number) => string,
): string {
  if (b.code === "KMR-STAY-003") {
    const ref = b.invoice_number || b.folio
    const amt = b.credit_shortfall && b.credit_shortfall > 0 ? b.credit_shortfall : b.amount
    const base = t("Cannot change dates because a billed night is on a closed or invoiced folio.")
    if (b.redacted || !ref) return base
    return amt != null ? `${base} (${ref} · ${fmtAmt(amt)})` : `${base} (${ref})`
  }
  const base = t("Cannot change dates while a shared room bill is closed or audited.")
  if (b.redacted) return base
  const detail = [b.guest_name, b.folio].filter(Boolean).join(" · ")
  return detail ? `${base} (${detail})` : base
}

/** Shared preview panel for advance-billed nights falling outside a stay window.
 *  Used by ReservationDetail, TapeChart, GroupControl, CheckOutDialog, and FolioView. */
export default function BilledNightsPreview({
  plan,
  money,
  currency,
  context,
  reservation,
  onOpenCheckOut,
  onNavigate,
  folioHref,
  compact = false,
}: BilledNightsPreviewProps) {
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
  const moneyArg: string | MoneyContext | undefined = money ?? currency ?? undefined
  const fmt = (n: number) => fmtMoney(Math.abs(Number(n || 0)), moneyArg)
  const fmtSigned = (n: number) => {
    const val = Number(n || 0)
    const formatted = fmtMoney(Math.abs(val), moneyArg)
    return val < 0 ? `−${formatted}` : formatted
  }

  const hasBlocked = plan.blocked.length > 0
  const hasAudited = plan.nights.some((n) => n.state === "audited") || Boolean(plan.requires?.supervisor)
  const creditAmt = plan.credit_total
  const overageAmt = Number(plan.overage_total ?? 0)
  const repostAmt = Number(plan.repost_total ?? 0)
  const netCreditAmt = plan.net_credit_total ?? creditAmt
  const visibleFolios = (plan.by_folio ?? []).filter((fb) => !fb.redacted && fb.folio)

  return (
    <div
      data-testid="billed-nights-preview"
      aria-live="polite"
      className={cn(
        "space-y-2 rounded-xl border text-start",
        compact ? "p-2.5 text-xs" : "p-3 text-sm",
        hasBlocked
          ? "border-danger-line bg-danger-subtle text-danger-ink"
          : "border-warning-line-strong bg-warning-subtle text-warning-ink",
      )}
    >
      <div className="flex items-start gap-2 font-semibold">
        {hasBlocked ? (
          <AlertCircle className="mt-0.5 size-4 shrink-0" aria-hidden />
        ) : (
          <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
        )}
        <span className="min-w-0 flex-1 break-words">
          {t("Billed nights to credit: {nights}", { nights: plan.nights.length })}
        </span>
      </div>

      {plan.nights.length > 0 && (
        <ul className="space-y-1.5">
          {plan.nights.map((night) => (
            <li
              key={night.date}
              data-night={night.date}
              className="space-y-1 rounded-lg bg-surface/75 px-2.5 py-1.5 text-ink"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="flex flex-wrap items-center gap-1.5 font-medium">
                  <span>{formatNightLabel(night.date, money?.locale)}</span>
                  <span className="text-xs text-muted-ink tabular-nums">({night.date})</span>
                  {night.state === "audited" && (
                    <span className="inline-flex items-center gap-1 rounded bg-warning-muted px-1.5 py-0.5 text-[11px] font-semibold text-warning-ink">
                      <ShieldAlert className="size-3" aria-hidden />
                      {t("Audited")}
                    </span>
                  )}
                </span>
                {night.total != null ? (
                  <span dir="ltr" className="inline-block shrink-0 font-semibold tabular-nums">
                    −{fmt(night.total)}
                  </span>
                ) : (
                  <span className="text-xs text-muted-ink">{t("Restricted")}</span>
                )}
              </div>
              {!compact && night.lines.length > 0 && (
                <ul className="space-y-0.5 text-xs text-secondary-ink">
                  {night.lines.map((line, idx) => (
                    <li key={line.name ?? `${night.date}-${idx}`} className="flex flex-wrap items-center justify-between gap-2">
                      <span className="min-w-0 break-words">
                        {t(line.charge_type)} ·{" "}
                        {line.redacted ? t("Restricted folio") : payeeFolioLabel(line.payee, t)}
                        {line.is_co_sharer && line.co_sharer_guest ? ` (${line.co_sharer_guest})` : ""}
                        {line.settled_elsewhere ? ` · ${t("Settled by credit note")}` : ""}
                      </span>
                      {line.total != null && !line.redacted && (
                        <span dir="ltr" className="inline-block shrink-0 tabular-nums">
                          −{fmt(line.total)}
                        </span>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </li>
          ))}
        </ul>
      )}

      {!hasBlocked && (
        <dl className="space-y-1 border-t border-warning-line/70 pt-2 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <dt className="font-medium">{t("Credit to the bill")}</dt>
            <dd className="font-semibold">
              {creditAmt != null ? (
                <span dir="ltr" className="inline-block tabular-nums">
                  −{fmt(creditAmt)}
                </span>
              ) : (
                t("Restricted")
              )}
            </dd>
          </div>
          {overageAmt > 0 && (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <dt>{t("Package overage")}</dt>
              <dd>
                <span dir="ltr" className="inline-block tabular-nums">
                  +{fmt(overageAmt)}
                </span>
              </dd>
            </div>
          )}
          {(overageAmt > 0 || repostAmt > 0) && netCreditAmt != null && (
            <div className="flex flex-wrap items-center justify-between gap-2 font-semibold">
              <dt>{t("Net credit")}</dt>
              <dd>
                <span dir="ltr" className="inline-block tabular-nums">
                  −{fmt(netCreditAmt)}
                </span>
              </dd>
            </div>
          )}
          {visibleFolios.map((fb) => (
            <div key={fb.folio} className="space-y-0.5">
              {fb.balance_after != null && (
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <dt>
                    {t("Balance after")}
                    {visibleFolios.length > 1 && fb.folio ? ` (${fb.folio})` : ""}
                  </dt>
                  <dd className="font-medium">
                    <span dir="ltr" className="inline-block tabular-nums">
                      {fmtSigned(fb.balance_after)}
                    </span>
                  </dd>
                </div>
              )}
              {Number(fb.refund_due ?? 0) > 0 && (
                <div className="flex flex-wrap items-center justify-between gap-2 font-medium">
                  <dt>{t("Refund due")}</dt>
                  <dd>
                    <span dir="ltr" className="inline-block tabular-nums">
                      {fmt(Number(fb.refund_due))}
                    </span>
                  </dd>
                </div>
              )}
            </div>
          ))}
        </dl>
      )}

      {(plan.co_sharers?.length ?? 0) > 0 && (
        <div className="rounded-lg bg-surface/75 px-2.5 py-1.5 text-xs text-secondary-ink">
          <p className="font-medium text-ink">{t("Shared room — co-sharer nights also reversed for re-billing")}</p>
          <ul className="mt-1 space-y-0.5">
            {(plan.co_sharers ?? []).map((cs, i) => (
              <li key={cs.reservation ?? i} className="flex flex-wrap items-center justify-between gap-2">
                <span>{cs.redacted ? t("Restricted folio") : `${cs.guest_name || cs.reservation} · ${(cs.nights ?? []).join(", ")}`}</span>
                {cs.credit != null && !cs.redacted && (
                  <span dir="ltr" className="inline-block tabular-nums">
                    −{fmt(cs.credit)}
                  </span>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}

      {hasBlocked && (
        <ul role="alert" className="space-y-2 border-t border-danger-line/70 pt-2 text-xs">
          {plan.blocked.map((b, i) => {
            const target = b.folio && !b.redacted ? b.folio : null
            const href = target ? (folioHref ? folioHref(target) : `/billing/${encodeURIComponent(target)}`) : null
            const external = Boolean(folioHref)
            return (
              <li key={`${b.code}-${b.folio ?? ""}-${b.night}-${i}`} className="space-y-1">
                <p className="font-medium">{blockExplanation(b, t, fmt)}</p>
                {href && (
                  external ? (
                    <a
                      href={href}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex min-h-11 items-center gap-1 font-semibold underline sm:min-h-9"
                    >
                      {t("Open folio")}
                      <ExternalLink className="size-3.5" aria-hidden />
                    </a>
                  ) : (
                    <Link
                      to={href}
                      onClick={onNavigate}
                      className="inline-flex min-h-11 items-center gap-1 font-semibold underline sm:min-h-9"
                    >
                      {t("Open folio")}
                      <ExternalLink className="size-3.5" aria-hidden />
                    </Link>
                  )
                )}
              </li>
            )
          })}
        </ul>
      )}

      {!hasBlocked && hasAudited && (
        <div className="flex flex-col gap-1 border-t border-warning-line/70 pt-2 text-xs">
          <p className="flex items-start gap-1.5 font-medium">
            <ShieldAlert className="mt-0.5 size-3.5 shrink-0" aria-hidden />
            <span>
              {t("Includes audited nights from a closed business day. Finance or Hotel Admin sign-off is required.")}
            </span>
          </p>
          {context === "tape" && reservation && (
            <div className="space-y-1">
              <p>{t("Open the reservation to get Finance or Hotel Admin sign-off.")}</p>
              <Link
                to={`/reservations?q=${encodeURIComponent(reservation)}`}
                onClick={onNavigate}
                className="inline-flex min-h-11 items-center gap-1 font-semibold text-accent-ink underline sm:min-h-9"
              >
                {t("Open reservation")}
                <ExternalLink className="size-3.5" aria-hidden />
              </Link>
            </div>
          )}
        </div>
      )}

      {(plan.notices?.length ?? 0) > 0 && (
        <ul className="space-y-1 border-t border-warning-line/70 pt-2 text-xs">
          {plan.notices
            .filter((n) => !n.redacted && n.message)
            .map((n, i) => (
              <li key={`${n.code}-${n.folio ?? ""}-${i}`} className="flex items-start gap-1.5">
                <Info className="mt-0.5 size-3.5 shrink-0" aria-hidden />
                <span>{n.message}</span>
              </li>
            ))}
        </ul>
      )}

      {!hasBlocked && (context === "amend" || context === "tape") && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-warning-line/70 pt-2 text-xs">
          <span>
            {t("No early-departure charge is posted here. If the guest is leaving early, use Check out instead.")}
          </span>
          {onOpenCheckOut && (
            <button
              type="button"
              onClick={onOpenCheckOut}
              className="inline-flex min-h-11 items-center font-semibold text-accent-ink underline sm:min-h-9"
            >
              {t("Check out")}
            </button>
          )}
        </div>
      )}
    </div>
  )
}
