import { useState } from "react"
import { Pencil } from "lucide-react"
import { useT } from "../../lib/i18n"
import {
  fixedRateApproval,
  needsRateReason,
  type Line,
  type Preview,
  type RateReason,
  type PriceCurrency,
} from "../../lib/quickReservation"
import { useLocale } from "../../lib/money"
import { formatFxRate, tariffDate } from "../ContractTariff"
import SupervisorSignOff from "../SupervisorSignOff"

export type RateLine = Pick<Line, "fixed_rate" | "pin" | "supervisor" | "id">
export default function CurrencyRateField({
  line,
  currencies,
  home,
  change,
  inclusive,
  preview,
  reasons = [],
  raiseLimit,
  canSetRate,
}: {
  line: RateLine
  currencies: PriceCurrency[]
  home: string
  change: (patch: Partial<RateLine>) => void
  canSetRate?: boolean
  raiseLimit?: number
  inclusive?: boolean
  preview?: Preview
  reasons?: RateReason[]
}) {
  const { t } = useT()
  const loc = useLocale()
  const [selected, select] = useState(home)
  const f = line.fixed_rate
  const currency =
    f?.currency ||
    (currencies.some((c) => c.currency === selected && c.status === "Available")
      ? selected
      : currencies.find((c) => c.status === "Available")?.currency || "")
  return (
    <div className="flex min-w-0 flex-wrap items-end gap-2">
      <label>
        {t("Currency")}
        <select
          aria-label={t("Currency")}
          value={currency}
          onChange={(e) => {
            select(e.target.value)
            if (f) change({ fixed_rate: { ...f, currency: e.target.value } })
          }}
        >
          {currencies.map((c) => (
            <option
              key={c.currency}
              value={c.currency}
              disabled={c.status !== "Available"}
              title={t(c.status)}
            >
              {c.currency}
              {c.status !== "Available" && " · " + t(c.status)}
            </option>
          ))}
        </select>
      </label>
      {!f ? (
        <button
          type="button"
          disabled={!currency}
          aria-label={t("Edit nightly rate")}
          onClick={() =>
            change({
              fixed_rate: {
                amount: 0,
                currency,
                basis: inclusive ? "gross" : "net",
                reason_code: "",
                note: "",
              },
            })
          }
        >
          <Pencil size={16} />
        </button>
      ) : (
        <>
          <label>
            {t("Nightly rate")}
            <input
              type="number"
              step="any"
              min="0"
              value={f.amount || ""}
              aria-invalid={!(f.amount > 0)}
              onChange={(e) => change({ fixed_rate: { ...f, amount: Number(e.target.value) } })}
            />
          </label>
          <label>
            {t("Tax basis")}
            <select
              aria-label={t("Tax basis")}
              value={f.basis}
              onChange={(e) =>
                change({
                  fixed_rate: { ...f, basis: e.target.value === "gross" ? "gross" : "net" },
                })
              }
            >
              <option value="gross">{t("incl. tax")}</option>
              <option value="net">{t("excl. tax")}</option>
            </select>
          </label>
          <button onClick={() => change({ fixed_rate: undefined, supervisor: "", pin: "" })}>
            {t("Use published rate")}
          </button>
          {preview?.approval_waived_by_policy && <span>{t("Approval waived by property policy")}</span>}
          {!!preview?.cut_pct && <span>{t("−{n}%", { n: Number(preview.cut_pct.toFixed(1)) })}</span>}
          {!!preview?.raise_pct && <span>{t("+{n}%", { n: Number(preview.raise_pct.toFixed(1)) })}</span>}
          {raiseLimit != null && <span>{t("Desk raise limit: {n}%", { n: raiseLimit })}</span>}
          {preview?.fx_rate != null && preview.fx_date && (
            <span>
              {t("Locked rate: 1 {currency} = {rate} {home} · {date}", {
                currency,
                rate: formatFxRate(preview.fx_rate, loc.locale),
                home,
                date: tariffDate(preview.fx_date, loc.locale),
              })}
            </span>
          )}
          {needsRateReason(preview) && <RateReasonFields {...{ line, change, reasons }} required />}
          <FixedRateSignOff {...{ line, preview, reasons, canSetRate, change }} />
        </>
      )}
    </div>
  )
}

export function FixedRateSignOff({
  line, preview, reasons, canSetRate, change,
}: {
  line: RateLine
  preview?: Preview
  reasons?: RateReason[]
  canSetRate?: boolean
  change: (patch: Partial<RateLine>) => void
}) {
  const reason = reasons?.find((r) => r.name === line.fixed_rate?.reason_code)
  const approval = fixedRateApproval(preview, reason, canSetRate)
  if (!approval?.needs_supervisor) return null
  return (
    <SupervisorSignOff
      supervisors={approval.supervisors ?? []}
      supervisor={line.supervisor}
      pin={line.pin}
      onSupervisor={(supervisor) => change({ supervisor })}
      onPin={(pin) => change({ pin })}
    />
  )
}

export function RateReasonFields({
  line,
  change,
  reasons,
  required = false,
}: {
  line: RateLine
  change: (patch: Partial<RateLine>) => void
  reasons: RateReason[]
  required?: boolean
}) {
  const { t } = useT()
  const f = line.fixed_rate
  if (!f) return null
  return (
    <>
      <label>
        {t("Reason code")}
        <select
          aria-label={t("Reason code")}
          required={required}
          value={f.reason_code}
          onChange={(e) => change({ fixed_rate: { ...f, reason_code: e.target.value } })}
        >
          <option value="">{t("Select")}</option>
          {reasons.map((r) => (
            <option key={r.name} value={r.name}>
              {t(r.description || r.code || r.name)}
            </option>
          ))}
        </select>
      </label>
      <label>
        {t("Note")}
        <input
          required={!!reasons.find((r) => r.name === f.reason_code)?.requires_supervisor}
          value={f.note}
          onChange={(e) => change({ fixed_rate: { ...f, note: e.target.value } })}
        />
      </label>
    </>
  )
}
