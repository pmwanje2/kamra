import { useState } from "react"
import { Pencil } from "lucide-react"
import { useT } from "../../lib/i18n"
import { needsRateReason, type Line, type Preview, type PriceCurrency } from "../../lib/quickReservation"
import SupervisorSignOff from "../SupervisorSignOff"

export default function CurrencyRateField({
  line,
  currencies,
  home,
  change,
  inclusive,
  preview,
  reasons = [],
}: {
  line: Line
  currencies: PriceCurrency[]
  home: string
  change: (patch: Partial<Line>) => void
  inclusive?: boolean
  preview?: Preview
  reasons?: { name: string; description: string }[]
}) {
  const { t } = useT()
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
                basis: inclusive ? "inclusive" : "exclusive",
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
                  fixed_rate: { ...f, basis: e.target.value === "inclusive" ? "inclusive" : "exclusive" },
                })
              }
            >
              <option value="inclusive">{t("incl. tax")}</option>
              <option value="exclusive">{t("excl. tax")}</option>
            </select>
          </label>
          <button onClick={() => change({ fixed_rate: undefined, supervisor: "", pin: "" })}>
            {t("Use published rate")}
          </button>
          {preview?.approval_waived_by_policy && <span>{t("Approved by policy")}</span>}
          {!!(preview?.raise_pct || preview?.reduction_pct) && (
            <span>
              {preview?.raise_pct ? "+" : "−"}
              {preview?.raise_pct || preview?.reduction_pct}%
            </span>
          )}
          {needsRateReason(preview) && <RateReasonFields {...{ line, change, reasons }} required />}
          {preview?.needs_supervisor && (
            <SupervisorSignOff
              supervisors={preview.supervisors ?? []}
              supervisor={line.supervisor}
              pin={line.pin}
              onSupervisor={(supervisor) => change({ supervisor })}
              onPin={(pin) => change({ pin })}
            />
          )}
        </>
      )}
    </div>
  )
}

export function RateReasonFields({
  line,
  change,
  reasons,
  required = false,
}: {
  line: Line
  change: (patch: Partial<Line>) => void
  reasons: { name: string; description: string }[]
  required?: boolean
}) {
  const { t } = useT()
  const f = line.fixed_rate
  if (!f) return null
  return (
    <>
      <label>
        {t("Reason code")}
        <input
          list={"rate-reasons-" + line.id}
          required={required}
          value={f.reason_code}
          onChange={(e) => change({ fixed_rate: { ...f, reason_code: e.target.value } })}
        />
        <datalist id={"rate-reasons-" + line.id}>
          {reasons.map((r) => (
            <option key={r.name} value={r.name}>
              {t(r.description)}
            </option>
          ))}
        </datalist>
      </label>
      <label>
        {t("Note")}
        <input
          required={required}
          value={f.note}
          onChange={(e) => change({ fixed_rate: { ...f, note: e.target.value } })}
        />
      </label>
    </>
  )
}
