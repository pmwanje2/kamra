// One card slip or transfer that pays several bills. The server refuses a reference it already
// knows (KMR-PAY-004) until the cashier says why it is used again.
import { useEffect, useState } from "react"
import { useT } from "../lib/i18n"
import { cn } from "../lib/utils"

const plain = (text: string) => text.trim().split(/\s+/).join(" ").toLowerCase()

/** `reference` is what is typed now: the question goes away with the reference it was asked about. */
export function useSplitReason(error: string | null | undefined, reference: string) {
  const [asked, setAsked] = useState<{ refusals: string[]; reference: string } | null>(null)
  const [reason, setReason] = useState("")
  useEffect(() => {
    // the refused reference follows the code: "KMR-PAY-004: AUTH 77 is already used: ..."
    const refusal = error?.match(/KMR-PAY-004\s*[:：]\s*(.+)/s)?.[1]
    if (!refusal) return
    if (asked?.reference !== reference) setReason("")
    setAsked(last => ({ reference, refusals: [...last?.reference === reference ? last.refusals : [], plain(refusal)] }))
  // eslint-disable-next-line react-hooks/exhaustive-deps -- the reference that was refused, not the next one typed
  }, [error])
  const refused = (used: string) => !!plain(used) && !!asked?.refusals.some(text => text.startsWith(`${plain(used)} `))
  // two forms can show the same error: only the one that holds the refused reference asks
  const open = asked?.reference === reference && reference.split("\n").some(refused)
  return {
    open, reason, setReason,
    /** the server waits for a reason that is not typed yet */
    missing: open && !reason.trim(),
    /** request fields for a payment with this reference */
    args: (used: string) => open && reason.trim() && refused(used)
      ? { shared_reference_reason: reason.trim() } : {},
    clear: () => { setAsked(null); setReason("") },
  }
}

export default function SplitReason({ open, reason, setReason, className }: ReturnType<typeof useSplitReason> & { className?: string }) {
  const { t } = useT()
  if (!open) return null
  return (
    <label className="block text-sm text-secondary-ink">
      {t("This is one charge split over several bills. Say why:")}
      <input aria-label={t("Reason for the split")} required maxLength={140} value={reason}
        className={cn(className, "mt-1")} onChange={(e) => setReason(e.target.value)} />
    </label>
  )
}
