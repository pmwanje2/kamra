// Settling one bill with several payment modes at check-out (#597).
// Pure helpers, so the dialog stays small: totals, what is wrong, and how the
// lines are shared across the folios that owe money.

import { moneyEps, roundMoney } from "./money"

export type PayLine = {
  id: string; mode: string; amount: string; reference: string; key: string
  /** Set on a line in another currency than the hotel's. It pays one folio, at the quoted hotel value. */
  currency?: string
  folio?: string
  /** `unit` is the hotel value of the smallest coin of the line's currency */
  quote?: { home_amount: number; quote_id: string; rate: number; unit: number }
}
export type Owed = { folio: string; amount: number }

export const MAX_LINES = 20

// Cash is the only mode that can be taken without a reference.
export const isCash = (mode: string): boolean => mode === "Cash"

/** What a line is worth in the hotel currency. A foreign line is worth nothing until it has a quote. */
export const lineAmount = (line: PayLine, currency?: string, decimals?: number): number => {
  const value = line.currency ? line.quote?.home_amount ?? 0 : Number(line.amount)
  return Number.isFinite(value) ? roundMoney(value, currency, decimals) : 0
}

const sum = (values: number[]) => values.reduce((total, value) => total + value, 0)

/** What a single line pays: every bill in the hotel's currency, its own bill in another. */
export function lineDue(line: PayLine, due: Owed[], currency?: string, decimals?: number): number {
  const bills = line.currency ? due.filter((bill) => bill.folio === line.folio) : due
  return roundMoney(sum((bills.length ? bills : due.slice(0, 1)).map((bill) => bill.amount)), currency, decimals)
}

/** Whether the hotel clears `left` on the bill as rounding: the line is the nearest amount to what the bill needed.
 *  The server decides it the same way, in settlement_difference._conversion_rounding. */
const clears = ({ amount, quote }: PayLine, left: number) => {
  if (!quote) return false
  const off = (left + quote.home_amount - Number(amount) * quote.rate) / quote.unit
  return off > -0.5 - 1e-9 && off < 0.5 - 1e-9
}

/** What each folio still owes after the foreign lines, and whether one of those lines pays too much.
 *  A foreign line pays the nearest amount its smallest coin allows. The few units it is off by are cleared as
 *  rounding after the payment, so the hotel-currency lines keep the amount that was typed. */
function afterForeign(lines: PayLine[], due: number | Owed[], currency?: string, decimals?: number) {
  const foreign = lines.filter((l) => l.currency)
  const bills = typeof due === "number" ? [{ folio: undefined, amount: due }] : due
  let over = typeof due !== "number" && foreign.some((l) => !due.some((bill) => bill.folio === l.folio))
  const owed = bills.map(({ folio, amount }) => {
    const paying = folio === undefined ? foreign : foreign.filter((l) => l.folio === folio)
    const left = amount - sum(paying.map((l) => lineAmount(l, currency, decimals)))
    const paid = paying.length > 0 && (Math.abs(left) <= moneyEps(currency, decimals) || paying.some((l) => clears(l, left)))
    if (paying.length && left < 0 && !paid) over = true
    return { folio, paying, left: paid ? 0 : paying.length ? Math.max(0, left) : left }
  })
  const rest = sum(lines.filter((l) => !l.currency).map((l) => lineAmount(l, currency, decimals))) - sum(owed.map((bill) => bill.left))
  const rounded = owed.find((bill) => bill.left > 0 && rest !== 0 && bill.paying.some((l) => clears(l, -rest)))
  if (rounded) rounded.left += rest
  return { owed, over }
}

export function splitTotals(lines: PayLine[], due: number | Owed[], currency?: string, decimals?: number) {
  const home = sum(lines.filter((l) => !l.currency).map((l) => lineAmount(l, currency, decimals)))
  const { owed } = afterForeign(lines, due, currency, decimals)
  return {
    entered: roundMoney(sum(lines.map((l) => lineAmount(l, currency, decimals))), currency, decimals),
    left: roundMoney(sum(owed.map((bill) => bill.left)) - roundMoney(home, currency, decimals), currency, decimals),
  }
}

// The first thing that stops the cashier collecting, or null when the lines
// are ready. `msg` turns a message into the user's language.
export function splitProblem(
  lines: PayLine[],
  due: number | Owed[],
  msg: (s: string) => string,
  currency?: string,
  decimals?: number,
): string | null {
  if (lines.length === 0) return msg("Add a payment line.")
  for (const l of lines) {
    if (!l.mode) return msg("Choose a payment mode on every line.")
    if (!((l.currency ? Number(l.amount) : lineAmount(l, currency, decimals)) > 0))
      return msg("Every line needs an amount above zero.")
    if (!isCash(l.mode) && !l.reference.trim()) return msg("Enter a reference on every non-cash line.")
    if (l.currency && !l.quote) return msg("Wait for the settlement preview.")
  }
  if (afterForeign(lines, due, currency, decimals).over)
    return typeof due !== "number" && due.length > 1
      ? msg("A payment in another currency pays one bill. Add a line for each bill.")
      : msg("The lines add up to more than the balance.")
  const eps = moneyEps(currency, decimals)
  const { left } = splitTotals(lines, due, currency, decimals)
  if (left > eps) return msg("The lines do not cover the balance yet.")
  if (left < -eps) return msg("The lines add up to more than the balance.")
  return null
}

export type PaymentRow = {
  folio: string
  mode: string
  amount: number
  currency?: string
  quote_id?: string
  reference?: string
  kind: "Payment"
  idempotency_key: string
}

// Share the lines across the folios that owe, in order, splitting a line where
// one folio's balance ends. Each row carries a stable idempotency key (the
// line's key plus the folio) so a retry never pays twice. A line in another
// currency goes to its own folio whole, before the others fill the rest.
export function allocate(
  lines: PayLine[],
  owed: Owed[],
  currency?: string,
  decimals?: number,
): PaymentRow[] {
  const eps = moneyEps(currency, decimals)
  const rows: PaymentRow[] = lines.filter((l) => l.currency).map((line) => ({
    folio: line.folio ?? "", mode: line.mode, amount: Number(line.amount), kind: "Payment",
    currency: line.currency, quote_id: line.quote?.quote_id,
    reference: line.reference.trim() || undefined,
    idempotency_key: `${line.key}:${line.folio}`,
  }))
  const need = afterForeign(lines, owed, currency, decimals).owed
    .map((o) => ({ folio: o.folio ?? "", left: roundMoney(o.left, currency, decimals) }))
  let f = 0
  for (const line of lines) {
    if (line.currency) continue
    let todo = lineAmount(line, currency, decimals)
    while (todo > eps && f < need.length) {
      const take = roundMoney(Math.min(todo, need[f].left), currency, decimals)
      if (take > 0) {
        rows.push({
          folio: need[f].folio, mode: line.mode, amount: take, kind: "Payment",
          reference: line.reference.trim() || undefined,
          idempotency_key: `${line.key}:${need[f].folio}`,
        })
      }
      todo = roundMoney(todo - take, currency, decimals)
      need[f].left = roundMoney(need[f].left - take, currency, decimals)
      if (need[f].left <= eps) f += 1
    }
  }
  return rows
}
