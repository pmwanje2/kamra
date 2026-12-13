import { fmtAmount } from "../lib/money"
import { useT } from "../lib/i18n"

export interface PendingRefund {
  currency: string
  amount: number
  role: string
  kind?: "folio" | "deposit_refund"
  workflow_state?: string
  lane?: "desk" | "treasury"
}

export function PendingRefundStatus({ rows = [] }: { rows?: PendingRefund[] }) {
  const { t } = useT()
  return <>{rows.map((row, i) => {
    const isDeposit = row.kind === "deposit_refund"
    const message = isDeposit
      ? t("Security deposit refund pending: {currency} {amount} (awaiting {role})", {
          currency: row.currency, amount: fmtAmount(row.amount, row.currency), role: t(row.role),
        })
      : t("Refund pending: {currency} {amount} (awaiting {role})", {
          currency: row.currency, amount: fmtAmount(row.amount, row.currency), role: t(row.role),
        })
    return <p key={i} role="status" data-refund-kind={row.kind ?? "folio"} className="flex flex-wrap items-center gap-2 rounded-lg bg-warning-subtle p-3 text-warning-ink print:hidden">
      {isDeposit && <span className="rounded-full bg-violet-subtle px-2 py-0.5 text-xs font-medium text-violet-ink">
        {t("Security deposit")}
      </span>}
      {isDeposit && row.lane === "treasury" && <span className="rounded-full bg-info-subtle px-2 py-0.5 text-xs font-medium text-info-ink">
        {t("Treasury")}
      </span>}
      <span>{message}</span>
    </p>
  })}</>
}
