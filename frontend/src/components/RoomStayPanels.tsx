/*  The front office's work for the guest in a room, inside the room panel:
    guest requests (service tickets) and the stay's bill. Everything goes
    through the existing endpoints and their role gates: create_ticket /
    advance_ticket, post_stay_charge (billing rules pick the folio) and
    add_folio_payment (cashier PIN and open till rules). */

import { NoPaymentMethods } from "./TenderPicker"
import SplitReason, { useSplitReason } from "./SplitReason"
import TenderCurrency, { useTenderCurrency } from "./TenderCurrency"
import { SettlementPreview } from "./SettlementPreview"
import { useCallback, useEffect, useState } from "react"
import { Link } from "react-router-dom"
import { PostedReceiptLinks, type ReceiptRow, usePostedReceipt } from "./DepositPanel"
import { call, newIdempotencyKey } from "../lib/api"
import { serverError } from "../lib/resource"
import { fmtMoney, sellsAlcohol, useLocale } from "../lib/money"
import { useCashierAuth } from "../lib/cashierAuth"
import { useT, t as translate } from "../lib/i18n"
import { cn } from "../lib/utils"
import { Badge } from "./ui/badge"
import { Button } from "./ui/button"
import type { RoomDetail } from "../lib/rooms"


const inputCls =
  "block min-h-11 w-full min-w-0 rounded-lg border border-control bg-surface px-3 text-base " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-focus"

const CATEGORIES = [
  "Housekeeping", "Room Service", "Maintenance", "Front Desk", "Concierge", "Complaint", "Other",
]
const PRIORITIES = ["Low", "Medium", "High", "Urgent"]
const CHARGE_TYPES = [
  "Food & Beverage", "Minibar", "Laundry", "Spa", "Taxi",
  "Early Check-in", "Late Checkout", "Pet Charge", "Misc",
]

function Note({ tone, children }: { tone: "error" | "ok"; children: React.ReactNode }) {
  return (
    <div
      className={cn(
        "mb-3 rounded-lg border px-3 py-2 text-sm",
        tone === "error"
          ? "border-danger-line bg-danger-subtle text-danger-ink"
          : "border-success-line bg-success-subtle text-success-ink",
      )}
    >
      {children}
    </div>
  )
}

// --- Guest requests -----------------------------------------------------------

interface Ticket {
  name: string
  subject: string
  category: string
  priority: string
  status: string
  room: string | null
  due_by: string | null
  overdue: boolean
  creation: string
}

export function GuestRequests({ d, onChanged }: { d: RoomDetail; onChanged: () => void }) {
  const { t } = useT()
  const [rows, setRows] = useState<Ticket[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [form, setForm] = useState({ subject: "", category: "Housekeeping", priority: "Medium" })

  const load = useCallback(() => {
    call<Ticket[]>("kamra.api.tickets_list", { property: d.room.property })
      .then((all) => setRows(all.filter((x) => x.room === d.room.name)))
      .catch((e) => setError(serverError(e)))
  }, [d.room.property, d.room.name])
  useEffect(load, [load])

  async function act(fn: () => Promise<unknown>) {
    setBusy(true)
    setError(null)
    try {
      await fn()
      load()
      onChanged()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div>
      {error && <Note tone="error">{translate(error)}</Note>}
      <h3 className="mb-2 text-sm font-semibold text-ink">{t("Open requests")}</h3>
      {rows === null ? (
        <p className="text-sm text-muted-ink">{t("Loading…")}</p>
      ) : rows.length === 0 ? (
        <p className="text-sm text-muted-ink">{t("No open requests for this room.")}</p>
      ) : (
        <ul className="space-y-2">
          {rows.map((x) => (
            <li key={x.name} className="rounded-xl border border-line p-3">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-medium text-ink">{x.subject}</span>
                <Badge tone={x.status === "In Progress" ? "sky" : "amber"}>{t(x.status)}</Badge>
                {x.overdue && <Badge tone="rose">{t("Overdue")}</Badge>}
              </div>
              <div className="mt-0.5 text-xs text-muted-ink">
                {t(x.category)} · {t(x.priority)}
              </div>
              <div className="mt-2 flex flex-wrap gap-2">
                {x.status === "Open" && (
                  <Button
                    variant="outline"
                    className="min-h-11"
                    disabled={busy}
                    onClick={() =>
                      act(() => call("kamra.api.advance_ticket", { ticket: x.name, status: "In Progress" }))
                    }
                  >
                    {t("Start")}
                  </Button>
                )}
                <Button
                  className="min-h-11"
                  disabled={busy}
                  onClick={() =>
                    act(() => call("kamra.api.advance_ticket", { ticket: x.name, status: "Resolved" }))
                  }
                >
                  {t("Done")}
                </Button>
                <Button
                  variant="ghost"
                  className="min-h-11"
                  disabled={busy}
                  onClick={() =>
                    act(() => call("kamra.api.advance_ticket", { ticket: x.name, status: "Cancelled" }))
                  }
                >
                  {t("Cancel request")}
                </Button>
              </div>
            </li>
          ))}
        </ul>
      )}

      <h3 className="mb-2 mt-6 text-sm font-semibold text-ink">{t("New request")}</h3>
      <div className="space-y-3 rounded-xl border border-line p-3">
        <label className="block text-sm text-secondary-ink">
          {t("What does the guest need?")}
          <input
            value={form.subject}
            onChange={(e) => setForm({ ...form, subject: e.target.value })}
            placeholder={t("Extra towels, AC not cooling…")}
            className={cn(inputCls, "mt-1")}
          />
        </label>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <label className="block text-sm text-secondary-ink">
            {t("Team")}
            <select
              value={form.category}
              onChange={(e) => setForm({ ...form, category: e.target.value })}
              className={cn(inputCls, "mt-1")}
            >
              {CATEGORIES.map((c) => (
                <option key={c} value={c}>
                  {t(c)}
                </option>
              ))}
            </select>
          </label>
          <label className="block text-sm text-secondary-ink">
            {t("Priority")}
            <select
              value={form.priority}
              onChange={(e) => setForm({ ...form, priority: e.target.value })}
              className={cn(inputCls, "mt-1")}
            >
              {PRIORITIES.map((c) => (
                <option key={c} value={c}>
                  {t(c)}
                </option>
              ))}
            </select>
          </label>
        </div>
        <Button
          className="min-h-11 px-4"
          disabled={busy || !form.subject.trim()}
          onClick={() =>
            act(async () => {
              await call("kamra.api.create_ticket", {
                property: d.room.property,
                subject: form.subject.trim(),
                category: form.category,
                priority: form.priority,
                room: d.room.name,
                reservation: d.stay?.name,
                guest: d.stay?.guest,
              })
              setForm({ ...form, subject: "" })
            })
          }
        >
          {t("Add request")}
        </Button>
      </div>
      <p className="mt-3 text-xs text-muted-ink">
        <Link to="/tickets" className="text-accent-ink hover:underline">
          {t("All guest requests")}
        </Link>
      </p>
    </div>
  )
}

// --- Folio and billing ------------------------------------------------------

interface FolioRow {
  receipts?: ReceiptRow[]
  name: string
  folio_type: string
  status: string
  grand_total: number
  payments_total: number
  balance: number
  settlement_balance?: number | null
  net_collectible_balance?: number | null
  credit_status?: "Credited" | "Partially credited" | null
  /** the company a Company or Group bill goes to */
  company?: string | null
}

function collectible(folio: FolioRow) {
  return folio.settlement_balance ?? folio.net_collectible_balance ?? folio.balance
}

interface FolioDoc {
  name: string
  charges: { name: string; posting_date: string; charge_type: string; description: string; total: number; amount: number }[]
  payments: { name: string; posting_date: string; mode: string; amount: number; payment_kind?: string }[]
}

export function StayBilling({ d, onChanged }: { d: RoomDetail; onChanged: () => void }) {
  const { t } = useT()
  const loc = useLocale()
  const stay = d.stay!
  const { ensureUnlocked, status: pinStatus } = useCashierAuth()
  const [folios, setFolios] = useState<FolioRow[] | null>(null)
  const [guest, setGuest] = useState<FolioDoc | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [ok, setOk] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const rates = loc.tax_rates
  const [charge, setCharge] = useState({
    charge_type: "Food & Beverage",
    description: "",
    amount: "",
    gst_rate: "0",
    is_alcohol: false,
  })
  const [pay, setPay] = useState<{ folio: string; mode: string; currency: string; amount?: string; reference: string }>(
    { folio: "", mode: "", currency: "", amount: "", reference: "" })
  const payFolio = folios?.find((f) => f.name === pay.folio)
  const payDue = payFolio ? Math.max(0, collectible(payFolio)) : 0
  const tender = useTenderCurrency(d.room?.property ?? "", loc, pay, { balance: payDue, folio: pay.folio || undefined, refusal: error })
  const split = useSplitReason(error, pay.reference)
  // one key per Collect press: a retry after a lost response replays (#550)
  const { receipt, posted, prepare, preference } = usePostedReceipt(d.room?.property || null)
  const [payKey, setPayKey] = useState(newIdempotencyKey)

  const load = useCallback(() => {
    Promise.all([
      call<FolioRow[]>("kamra.api.reservation_folios", { reservation: stay.name }),
      call<FolioDoc | null>("kamra.api.get_folio", { reservation: stay.name }),
    ])
      .then(([rows, g]) => {
        setFolios(rows)
        setGuest(g)
        const open = rows.find((r) => r.status === "Open" && r.folio_type === "Guest") ?? rows[0]
        setPay((p) => ({ ...p, folio: (rows.find((row) => row.name === p.folio) ?? open)?.name ?? "", amount: undefined }))
      })
      .catch((e) => setError(serverError(e)))
  }, [stay.name])
  useEffect(load, [load])

  async function act(fn: () => Promise<unknown>, done: string, pending?: Window | null) {
    setBusy(true)
    setError(null)
    setOk(null)
    try {
      if (pinStatus?.required) await ensureUnlocked()
      await fn()
      setOk(done)
      load()
      onChanged()
    } catch (e) {
      pending?.close()
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  const lines = [
    ...(guest?.charges ?? []).map((c) => ({
      key: c.name,
      date: c.posting_date,
      label: c.description || t(c.charge_type),
      amount: Number(c.total || c.amount || 0),
      pay: false,
    })),
    ...(guest?.payments ?? []).map((p) => ({
      key: p.name,
      date: p.posting_date,
      label: `${t(p.payment_kind || "Payment")} · ${p.mode}`,
      amount: Number(p.amount || 0),
      pay: true,
    })),
  ]
    .sort((a, b) => (a.date < b.date ? 1 : a.date > b.date ? -1 : 0))
    .slice(0, 8)

  return (
    <div>
      {error && (
        <Note tone="error">
          {translate(error)}{" "}
          {/till|session|cashier/i.test(error) && (
            <Link to="/cashier" className="font-medium underline">
              {t("Open the till")}
            </Link>
          )}
        </Note>
      )}
      <PostedReceiptLinks rows={folios?.flatMap(f => f.receipts ?? [])} recent={receipt && folios?.some(f => f.name === receipt.folio) ? [receipt] : []} />
      {ok && <Note tone="ok">{ok}</Note>}

      <h3 className="mb-2 text-sm font-semibold text-ink">{t("Folios")}</h3>
      {folios === null ? (
        <p className="text-sm text-muted-ink">{t("Loading…")}</p>
      ) : folios.length === 0 ? (
        <p className="text-sm text-muted-ink">{t("No folio yet.")}</p>
      ) : (
        <ul className="space-y-2">
          {folios.map((f) => (
            <li
              key={f.name}
              className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-line px-3 py-2"
            >
              <span className="min-w-0">
                <span className="block font-medium text-ink">
                  {t("{type} folio", { type: t(f.folio_type) })}
                  {f.company && ` · ${f.company}`}
                  {f.status === "Closed" && ` · ${t("Closed")}`}
                </span>
                {f.credit_status && (
                  <Badge tone={f.credit_status === "Credited" ? "green" : "amber"}>
                    {f.credit_status === "Credited" ? t("Credited") : t("Partially credited")}
                  </Badge>
                )}
                <span className="block text-xs text-muted-ink">
                  {t("Bill {total} · paid {paid}", {
                    total: fmtMoney(f.grand_total),
                    paid: fmtMoney(f.payments_total),
                  })}
                </span>
              </span>
              <span className="flex flex-wrap items-center gap-3">
                <span
                  className={cn(
                    "tabular-nums text-base font-semibold",
                    collectible(f) > 0 ? "text-warning-ink" : "text-secondary-ink",
                  )}
                >
                  {fmtMoney(collectible(f))}
                </span>
                <Link
                  to={`/billing/${encodeURIComponent(f.name)}`}
                  className="inline-flex min-h-11 items-center rounded-lg px-2 text-sm font-medium text-accent-ink hover:bg-accent-subtle"
                >
                  {t("Open full folio")}
                </Link>
              </span>
            </li>
          ))}
        </ul>
      )}

      {lines.length > 0 && (
        <>
          <h3 className="mb-2 mt-5 text-sm font-semibold text-ink">{t("Recent lines")}</h3>
          <ul className="divide-y divide-line-subtle text-sm">
            {lines.map((l) => (
              <li key={l.key} className="flex items-center justify-between gap-3 py-1.5">
                <span className="min-w-0 truncate text-secondary-ink">
                  <span className="me-2 text-xs tabular-nums text-muted-ink">{l.date}</span>
                  {translate(l.label)}
                </span>
                <span className={cn("shrink-0 tabular-nums", l.pay ? "text-success-ink" : "text-ink")}>
                  {l.pay ? "-" : ""}
                  {fmtMoney(l.amount)}
                </span>
              </li>
            ))}
          </ul>
        </>
      )}

      <h3 className="mb-2 mt-6 text-sm font-semibold text-ink">{t("Post a charge")}</h3>
      <div className="space-y-3 rounded-xl border border-line p-3">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <label className="block text-sm text-secondary-ink">
            {t("Type")}
            <select
              value={charge.charge_type}
              onChange={(e) => setCharge({ ...charge, charge_type: e.target.value })}
              className={cn(inputCls, "mt-1")}
            >
              {CHARGE_TYPES.map((c) => (
                <option key={c} value={c}>
                  {t(c)}
                </option>
              ))}
            </select>
          </label>
          <label className="block text-sm text-secondary-ink">
            {t("Amount (before tax)")}
            <input
              inputMode="decimal"
              value={charge.amount}
              onChange={(e) => setCharge({ ...charge, amount: e.target.value })}
              className={cn(inputCls, "mt-1")}
            />
          </label>
          <label className="block text-sm text-secondary-ink">
            {t("What for")}
            <input
              value={charge.description}
              onChange={(e) => setCharge({ ...charge, description: e.target.value })}
              placeholder={t("Two club sandwiches")}
              className={cn(inputCls, "mt-1")}
            />
          </label>
          {/* no picker where the hotel charges no tax (its only rate is 0%) */}
          {!(rates.length === 1 && Number(rates[0]) === 0) && (
          <label className="block text-sm text-secondary-ink">
            {t("{tax} rate", { tax: loc.tax_label || t("Tax") })}
            <select
              value={charge.gst_rate}
              onChange={(e) => setCharge({ ...charge, gst_rate: e.target.value })}
              className={cn(inputCls, "mt-1")}
            >
              {rates.map((r) => (
                <option key={r} value={String(r)}>
                  {r}%
                </option>
              ))}
            </select>
          </label>
          )}
        </div>
        {sellsAlcohol() && (
        <label className="flex min-h-11 items-center gap-2 text-sm text-secondary-ink">
          <input
            type="checkbox"
            className="size-5 accent-focus"
            checked={charge.is_alcohol}
            onChange={(e) => setCharge({ ...charge, is_alcohol: e.target.checked })}
          />
          {t("Alcohol")}
        </label>)}
        <p className="text-xs text-muted-ink">
          {t("The hotel's billing rules pick the folio, and food and drink take the hotel's food tax rate.")}
        </p>
        <Button
          className="min-h-11 px-4"
          disabled={busy || !(Number(charge.amount) > 0) || !charge.description.trim()}
          onClick={() =>
            act(async () => {
              await call("kamra.api.post_stay_charge", {
                reservation: stay.name,
                charge_type: charge.charge_type,
                description: charge.description.trim(),
                amount: Number(charge.amount),
                gst_rate: Number(charge.gst_rate),
                is_alcohol: charge.is_alcohol ? 1 : 0,
              })
              setCharge({ ...charge, description: "", amount: "", is_alcohol: false })
            }, t("Charge posted."))
          }
        >
          {t("Post charge")}
        </Button>
      </div>

      <h3 className="mb-2 mt-6 text-sm font-semibold text-ink">{t("Take a payment")}</h3>
      <div className="space-y-3 rounded-xl border border-line p-3">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          {(folios?.length ?? 0) > 1 && (
            <label className="block text-sm text-secondary-ink sm:col-span-2">
              {t("Folio")}
              <select
                value={pay.folio}
                onChange={(e) => setPay({ ...pay, folio: e.target.value, amount: undefined })}
                className={cn(inputCls, "mt-1")}
              >
                {(folios ?? []).map((f) => (
                  <option key={f.name} value={f.name}>
                    {t("{type} folio", { type: t(f.folio_type) })}{f.company ? ` · ${f.company}` : ""} · {fmtMoney(collectible(f))}
                  </option>
                ))}
              </select>
            </label>
          )}
          <label className="block text-sm text-secondary-ink">
            {t("How")}
            <select
              aria-label={t("Payment mode")}
              value={tender.mode}
              onChange={(e) => setPay({ ...pay, ...tender.choose(e.target.value) })}
              className={cn(inputCls, "mt-1")}
            >
              {tender.modes.map(({ mode }) => (
                <option key={mode} value={mode}>
                  {t(mode)}
                </option>
              ))}
            </select>
            <TenderCurrency {...tender} className={cn(inputCls, "mt-1")}
              onChange={(currency) => setPay({ ...pay, ...tender.choose(tender.mode, currency) })} />
          </label>
          <label className="block text-sm text-secondary-ink">
            {t("Amount")}
            <input
              inputMode="decimal"
              value={tender.amount}
              onChange={(e) => setPay({ ...pay, amount: e.target.value })}
              className={cn(inputCls, "mt-1")}
            />
          </label>
          <label className="block text-sm text-secondary-ink sm:col-span-2">
            {t("Reference (optional)")}
            <input
              value={pay.reference}
              onChange={(e) => setPay({ ...pay, reference: e.target.value })}
              className={cn(inputCls, "mt-1")}
            />
          </label>
          <SplitReason {...split} className={inputCls} />
        </div>
        {!tender.modes.length && <NoPaymentMethods currency={loc.currency} />}
        {tender.foreign && <SettlementPreview result={tender.result} amount={Number(tender.amount)} balance={payDue} decimals={tender.decimals} />}
        <Button
          className="min-h-11 px-4"
          disabled={busy || split.missing || !preference || !tender.ready || !pay.folio}
          onClick={() => {
            const pending = prepare()
            void act(async () => {
              await call("kamra.api.add_folio_payment", {
                folio: pay.folio, ...tender.args, kind: "Payment", amount: Number(tender.amount),
                reference: pay.reference || undefined, ...split.args(pay.reference), idempotency_key: payKey,
              })
              await posted(pay.folio, payKey, pending)
              setPayKey(newIdempotencyKey())
              setPay({ ...pay, amount: "", reference: "" })
              split.clear()
            }, t("Payment recorded."), pending)
          }}
        >
          {t("Record payment")}
        </Button>
      </div>
    </div>
  )
}
