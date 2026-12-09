import { useT } from "../lib/i18n"

export interface PendingRefund {
  currency: string
  amount: number
  role: string
}

export function PendingRefundStatus({ rows = [] }: { rows?: PendingRefund[] }) {
  const { t } = useT()
  return <>{rows.map((row, i) => <p key={i} role="status" className="rounded-lg bg-warning-subtle p-3 text-warning-ink print:hidden">
    {t("Refund pending: {currency} {amount} (awaiting {role})", {
      currency: row.currency, amount: row.amount, role: t(row.role),
    })}
  </p>)}</>
}
