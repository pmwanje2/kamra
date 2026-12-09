import { t } from "./i18n"

interface BillingLine {
  status?: "Pending" | "Approved" | "Rejected"
  pending?: boolean
  serial?: string | null
  request?: string
}

export interface BillingSubmission extends BillingLine {
  results?: BillingLine[]
  message?: string
}

export function billingOutcome(response: BillingSubmission) {
  const buckets: Record<"Posted" | "Pending" | "Rejected", BillingLine[]> = { Posted: [], Pending: [], Rejected: [] }
  for (const line of response.results?.length ? response.results : [response]) {
    const status = line.status === "Rejected" ? "Rejected" : (line.pending || line.status === "Pending") ? "Pending" : "Posted"
    buckets[status].push(line)
  }
  const rejectedOnly = buckets.Rejected.length > 0 && !buckets.Posted.length && !buckets.Pending.length
  const groups = [
    [t("Posted"), buckets.Posted], [t("Pending"), buckets.Pending], [t("Rejected"), buckets.Rejected],
  ] as const
  const present = groups.filter(([, lines]) => lines.length)
  let notice: string | null = null
  if (present.length > 1 || rejectedOnly) {
    notice = present.map(([label, lines]) => {
      const ids = lines.map(line => line.serial || line.request).filter(Boolean).join(", ")
      const heading = present.length > 1 ? `${label} (${lines.length})` : label
      return [heading, ids].filter(Boolean).join(" ")
    }).join(" · ")
  } else if (buckets.Pending.length) {
    notice = [t("Sent to a manager. It goes on the bill once approved."), response.message].filter(Boolean).join(" ")
  }
  return { notice, rejectedOnly }
}
