import { useEffect, useRef, useState } from "react"
import type { BookingInitial } from "../AppShell"
import { call, getCurrentProperty, newIdempotencyKey, serverError } from "../lib/api"
import { useCashierAuth } from "../lib/cashierAuth"
import { useT } from "../lib/i18n"
import { useLocale } from "../lib/money"
import { shiftDate } from "../lib/stay"
import { roomNeedsSupervisor } from "../lib/roomReadiness"
import {
  applyStayDates,
  resolveMealPlanForRatePlan,
  bookingRequest,
  canSellDayUse,
  defaultHoldExpiresOn,
  defaultRoomType,
  validateStay,
  handoff,
  newStay,
  preferFull,
  quoteArgs,
  rateProblem,
  restrictionApprovalKey,
  setPreferFull,
  stayNights,
  usePriceCurrencies,
  walkInArrival,
  signOffMissing,
  type Options,
  type QuickQuote,
  type Stay,
} from "../lib/quickReservation"
import { currencyText } from "./ContractTariff"
import { tenderNeedsReference } from "../lib/tender"
import { SettlementPreview, useSettlementQuote } from "./SettlementPreview"
import SplitReason, { useSplitReason } from "./SplitReason"
import DepositPanel, { type DepositState } from "./DepositPanel"
import GuestQuickFields from "./quick/GuestQuickFields"
import RoomLine from "./quick/RoomLine"
import StayBar from "./quick/StayBar"
import MoreDetailsDrawer from "./quick/MoreDetailsDrawer"

export default function QuickReservationDialog({
  initial,
  viewer,
  onClose,
  onBooked,
}: {
  initial: BookingInitial
  viewer: string
  onClose: () => void
  onBooked: () => void
}) {
  const { t } = useT()
  const loc = useLocale()
  const home = loc.currency
  const property = getCurrentProperty()
  const [s, set] = useState(() => newStay(initial))
  const [options, setOptions] = useState<Options | null>(null)
  const currencies = usePriceCurrencies(options, home)
  const [more, setMore] = useState(false)
  const [always, setAlways] = useState(() => preferFull(viewer))
  const [error, setError] = useState("")
  const [attempted, attempt] = useState(false)
  const [busy, setBusy] = useState(false)
  const [partial, setPartial] = useState("")
  const [deposit, setDeposit] = useState<{ reservation: string; deposit: DepositState } | null>(null)
  const [key] = useState(newIdempotencyKey)
  const [result, setResult] = useState<{ key: string; rows: QuickQuote[]; error?: string }>()
  const { status: pinStatus, ensureUnlocked } = useCashierAuth()
  const dialog = useRef<HTMLDivElement>(null)
  const nextId = useRef(2)
  const rememberedMeal = useRef<Record<number, string>>({})
  const holdExpiryEdited = useRef(Boolean(initial.hold_expires_on))
  const dayUseSellable = canSellDayUse(options)
  const change = (patch: Partial<Stay>) => {
    if ("hold_expires_on" in patch) {
      holdExpiryEdited.current = Boolean(patch.hold_expires_on)
    }
    set((prev) => {
      const next = { ...prev, ...patch }
      if ("check_in_date" in patch && !holdExpiryEdited.current && options) {
        next.hold_expires_on = defaultHoldExpiresOn(options, undefined, next.check_in_date)
      }
      return next
    })
  }
  const foreign = s.mode === "Walk-in" && s.currency !== home ? s.currency : ""
  const fx = useSettlementQuote(property, foreign, s.payment_amount)
  useEffect(() => {
    const opener = document.activeElement as HTMLElement | null
    dialog.current?.focus()
    return () => opener?.focus()
  }, [])
  useEffect(() => {
    let live = true
    call<Options>("kamra.api.booking_options", {
      property,
      ...(initial.date ? { date: initial.date } : {}),
    })
      .then((o) => {
        if (!live) return
        setOptions(o)
        const ratePlan = o.default_rate_plan || o.default_plan || ""
        const defaultMeal = o.meal_plans?.find(m => m.is_default)?.name || ""
        const meal = resolveMealPlanForRatePlan(o, ratePlan, defaultMeal)
        set((prev) => {
          const date =
            prev.mode === "Walk-in"
              ? walkInArrival(o)
              : initial.date || o.property?.local_datetime?.slice(0, 10) || prev.check_in_date
          return {
            ...prev,
            check_in_date: date,
            check_out_date: shiftDate(date, initial.nights || 1),
            check_in_time: o.property?.checkin_time?.slice(0, 5) || "",
            check_out_time: o.property?.checkout_time?.slice(0, 5) || "",
            hold_expires_on: holdExpiryEdited.current
              ? prev.hold_expires_on
              : defaultHoldExpiresOn(o, undefined, date),
            rooms: prev.rooms.map((r) => ({
              ...r,
              room_type: r.room_type || defaultRoomType(o),
              rate_plan: ratePlan,
              meal_plan: meal.mealPlan,
            })),
          }
        })
      })
      .catch((e) => {
        if (live) setError(serverError(e))
      })
    return () => {
      live = false
    }
  }, [property, initial])
  const request = JSON.stringify(s.rooms.map((r) => quoteArgs(property, s, r, options)))
  useEffect(() => {
    let live = true
    const args = JSON.parse(request) as ReturnType<typeof quoteArgs>[]
    if (
      args.some(
        (a) =>
          !a.room_type ||
          !a.check_in_date ||
          !a.check_out_date ||
          a.check_out_date < a.check_in_date ||
          (a.check_in_date === a.check_out_date && !dayUseSellable) ||
          (a.fixed_rate_amount != null && a.fixed_rate_amount <= 0),
      )
    )
      return
    const timer = setTimeout(() => {
      Promise.all(args.map((a) => call<QuickQuote>("kamra.api.get_quote", a)))
        .then((rows) => {
          if (live) setResult({ key: request, rows })
        })
        .catch((e) => {
          if (live) setResult({ key: request, rows: [], error: serverError(e) })
        })
    }, 250)
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [request, dayUseSellable])
  const current = result?.key === request ? result : undefined
  const rows = current?.rows ?? []
  const readinessPolicy =
    options?.property?.checkin_room_readiness ?? options?.checkin_room_readiness ?? "Warn only"
  const requiresInspection = Boolean(
    options?.property?.requires_inspection ?? options?.requires_inspection,
  )
  const roomBlocked = s.rooms
    .map((r, i) => {
      const q = rows[i]
      if (
        s.mode === "Walk-in" &&
        r.room &&
        roomNeedsSupervisor(r.roomStatus, readinessPolicy, requiresInspection) &&
        (!r.dirtyRoomReason?.trim() || !r.dirtyRoomSupervisor || !r.dirtyRoomPin?.trim())
      )
        return "Supervisor approval and reason are required for a room that isn't ready."
      if (
        q?.restriction?.allowed === false &&
        (s.rooms.length > 1 ||
          !r.restrictionReason?.trim() ||
          r.restrictionKey !== restrictionApprovalKey(property, s, r, q.restriction, options))
      )
        return q.restriction.summary || "This rate is restricted."
      if (
        s.rooms.length === 1 &&
        s.discount_value &&
        !r.fixed_rate &&
        q?.discount_governance?.eligible === false
      )
        return "This rate plan does not allow discounts."
      if (
        signOffMissing(q?.discount_governance, r.supervisor, r.pin) ||
        signOffMissing(q?.comp_governance, s.compSupervisor, s.compPin)
      )
        return "Manager sign-off required."
      if (
        q?.comp_governance?.require_employee_beneficiary &&
        (s.rooms.length > 1 || !s.staff_beneficiary.trim())
      )
        return "A staff beneficiary is required."
      return rateProblem(
        r,
        q?.fixed_rate,
        options?.fixed_rate_reason_codes,
        options?.can_set_rate,
        options?.rate_variance_confirm_pct,
      )
    })
    .find(Boolean)
  const split = useSplitReason(error, s.payment_reference)
  const missingWalkInReference =
    s.mode === "Walk-in" &&
    s.payment_amount > 0 &&
    tenderNeedsReference(loc, s.payment_mode) &&
    !s.payment_reference.trim()
  const blocked =
    roomBlocked || (missingWalkInReference ? "Enter the transaction reference" : undefined)
  const dialogAlert = error || current?.error || roomBlocked
  const homeAmounts = rows.map((quote, i) =>
    s.rooms[i].fixed_rate ? quote.fixed_rate?.total_home : quote.amount_after_tax,
  )
  const totalHome = homeAmounts.length === s.rooms.length &&
    homeAmounts.every((amount): amount is number => amount != null && Number.isFinite(amount))
    ? homeAmounts.reduce((sum, amount) => sum + amount, 0)
    : undefined
  const foreignTotals = new Map<string, number>()
  for (const [i, q] of rows.entries()) {
    const code = s.rooms[i].fixed_rate?.currency
    if (code && code !== home && q.fixed_rate?.total_quote_currency != null)
      foreignTotals.set(code, (foreignTotals.get(code) ?? 0) + q.fixed_rate.total_quote_currency)
  }
  const issues = validateStay(s, options)
  if (
    (s.mode === "Walk-in" && s.payment_amount < 0) ||
    (s.mode === "Walk-in" &&
      s.payment_amount > 0 &&
      (!s.payment_mode || !s.currency || (foreign && !fx?.quote)))
  )
    issues.push(["", "Check payment details."])
  const resize = (delta: number) =>
    change({
      rooms:
        delta < 0
          ? s.rooms.slice(0, -1)
          : [
              ...s.rooms,
              {
                ...s.rooms[0],
                id: nextId.current++,
                room: "",
                fixed_rate: undefined,
                supervisor: "",
                pin: "",
              },
            ],
    })
  async function submit() {
    attempt(true)
    if (issues.length || blocked || busy || rows.length !== s.rooms.length) return
    setBusy(true)
    setError("")
    try {
      if (s.mode === "Walk-in" && s.payment_amount > 0 && pinStatus?.required) await ensureUnlocked()
      const req = bookingRequest(property, { ...s, quote_id: fx?.quote?.quote_id || "" }, key, rows, options)
      const out = await call<{ reservation: string; deposit?: DepositState; skipped?: { reason: string }[] }>(
        req.method,
        { ...req.args, ...split.args(s.payment_reference) },
      )
      onBooked()
      let due = s.mode === "Hold" ? undefined : out.deposit
      if (
        !due &&
        s.mode !== "Hold" &&
        out.reservation &&
        req.method === "kamra.api.create_booking" &&
        options?.property?.deposit_pct
      ) {
        due = await call<{ deposit?: DepositState }>("kamra.api.reservation_detail", {
          reservation: out.reservation,
        })
          .then((detail) => detail.deposit)
          .catch(() => undefined)
      }
      if (due && out.reservation) setDeposit({ reservation: out.reservation, deposit: due })
      else if (out.skipped?.length) {
        setPartial(out.skipped.map((r) => r.reason).join(" · "))
        return
      } else onClose()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center overflow-hidden bg-canvas/80 p-2">
      <div
        role="dialog"
        aria-modal="true"
        tabIndex={-1}
        aria-labelledby="quick-title"
        ref={dialog}
        className="quick-book flex max-h-[calc(100dvh-1rem)] w-full max-w-6xl min-w-0 flex-col gap-3 overflow-hidden rounded-xl border border-line bg-surface p-4 text-sm text-ink shadow-xl"
        onKeyDown={(e) => {
          if (e.key === "Escape" && !busy) onClose()
          if (e.key !== "Tab") return
          const items = Array.from(
            e.currentTarget.querySelectorAll<HTMLElement>("button:enabled,input:enabled,select:enabled"),
          ).filter((el) => el.getClientRects().length)
          const first = items[0],
            last = items[items.length - 1]
          if (e.shiftKey && (document.activeElement === first || document.activeElement === dialog.current)) {
            e.preventDefault()
            last?.focus()
          } else if (!e.shiftKey && document.activeElement === last) {
            e.preventDefault()
            first?.focus()
          }
        }}
      >
        <style>{`
      .quick-grid {display:grid;grid-template-columns:repeat(auto-fit,minmax(7rem,1fr));gap:.5rem;align-items:end}
      .quick-book label {display:block;min-width:0}
      .quick-book :is(input:not([type=checkbox]),select) {display:block;border:1px solid var(--color-control);border-radius:.375rem;padding:.2rem .4rem;width:100%;min-width:0;background:var(--color-surface);height:2rem}
      .quick-book select[autocomplete="tel-country-code"] {width:5rem}
      .quick-book button {padding:.25rem .55rem;border-radius:.375rem}
      .quick-book [aria-invalid=true], .quick-book input:user-invalid {border-color:var(--color-danger-line-strong)}
      .quick-book button:disabled {opacity:.55}
      @media(max-width:719px){.quick-grid{grid-template-columns:minmax(0,1fr)}}
    `}</style>
        <header className="flex shrink-0 flex-wrap items-center justify-between gap-2">
          <h2 id="quick-title" className="text-lg font-semibold">
            {t("New booking")}
          </h2>
          {!deposit && (
            <div
              role="radiogroup"
              aria-label={t("Reservation mode")}
              className="flex rounded-lg border border-line"
            >
              {["Confirm", "Hold", "Walk-in"].map((mode) => (
                <button
                  key={mode}
                  role="radio"
                  aria-checked={s.mode === mode}
                  disabled={mode === "Walk-in" && s.rooms.length > 1}
                  className={s.mode === mode ? "bg-accent-subtle text-accent-ink" : ""}
                  onClick={() => {
                    if (mode !== "Walk-in" || !options) {
                      if (mode === "Hold" && !holdExpiryEdited.current) {
                        set((prev) => ({
                          ...prev,
                          mode,
                          hold_expires_on: defaultHoldExpiresOn(options, undefined, prev.check_in_date),
                        }))
                      } else {
                        change({ mode })
                      }
                      return
                    }
                    const date = walkInArrival(options)
                    const minNights = dayUseSellable ? 0 : 1
                    change(
                      applyStayDates(
                        s,
                        {
                          mode,
                          check_in_date: date,
                          check_out_date: shiftDate(
                            date,
                            Math.max(minNights, stayNights(s.check_in_date, s.check_out_date)),
                          ),
                        },
                        options, undefined, rememberedMeal.current,
                      ),
                    )
                  }}
                >
                  {t(mode)}
                </button>
              ))}
            </div>
          )}
        </header>
        {partial ? (
          <>
            <div data-booking-body className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto pe-0.5">
              <p role="alert">
                {t("Group booking result")} {partial}
              </p>
            </div>
            <footer className="flex shrink-0 flex-wrap items-center justify-end gap-2 border-t border-line pt-2">
              <button onClick={onClose}>{t("Close")}</button>
            </footer>
          </>
        ) : deposit ? (
          <>
            <div data-booking-body className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto pe-0.5">
              <DepositPanel
                {...deposit}
                guestPhone={s.phone}
                onChanged={(d) => setDeposit({ ...deposit, deposit: d })}
              />
            </div>
            <footer className="flex shrink-0 flex-wrap items-center justify-end gap-2 border-t border-line pt-2">
              <button onClick={onClose}>{t("Close")}</button>
            </footer>
          </>
        ) : (
          <>
            <div data-booking-body className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto pe-0.5">
              <StayBar stay={s} rememberedMeal={rememberedMeal.current} {...{ options, change, resize }} />
              {s.rooms.map((line, i) => (
                <RoomLine
                  key={line.id}
                  rememberedMeal={rememberedMeal.current}
                  {...{ line, options, currencies, home }}
                  stay={s}
                  quoted={!!rows[i]}
                  quote={rows[i]}
                  changeStay={change}
                  lastPreview={result?.rows[i]?.fixed_rate}
                  change={(patch) =>
                    set((prev) => ({
                      ...prev,
                      rooms: prev.rooms.map((r) => (r.id === line.id ? { ...r, ...patch } : r)),
                    }))
                  }
                  remove={() => change({ rooms: s.rooms.filter((r) => r.id !== line.id) })}
                />
              ))}
              {s.mode !== "Walk-in" && (
                <button className="self-start text-accent-ink" onClick={() => resize(1)}>
                  {t("+ Add room")}
                </button>
              )}
              <GuestQuickFields stay={s} {...{ options, change }} invalid={attempted} />
              {more && (
                <MoreDetailsDrawer
                  stay={s}
                  previews={(current ?? result)?.rows.map((q) => q.fixed_rate) ?? []}
                  totalHome={totalHome}
                  settlementQuote={fx}
                  {...{ options, change }}
                />
              )}
              {foreign && s.payment_amount > 0 && totalHome != null && (
                <SettlementPreview result={fx} amount={s.payment_amount} balance={totalHome} />
              )}
              {dialogAlert && (
                <p role="alert" className="text-danger-ink">
                  {t(dialogAlert)}
                </p>
              )}
              <SplitReason {...split} />
              {attempted && issues.length > 0 && (
                <section role="region" aria-label={t("Booking messages")} className="text-danger-ink">
                  {issues.map(([id, msg]) => (
                    <button key={msg} onClick={() => document.getElementById(id)?.focus()}>
                      {t(msg)}
                    </button>
                  ))}
                </section>
              )}
            </div>
            <footer className="flex shrink-0 flex-wrap items-center gap-2 border-t border-line pt-2">
              <button disabled={busy} aria-expanded={more} onClick={() => setMore(!more)}>
                {more ? t("More details ▾") : t("More details ▸")}
              </button>
              <button
                disabled={busy}
                onClick={() =>
                  window.dispatchEvent(new CustomEvent("kamra:open-booking", { detail: handoff(s, options) }))
                }
              >
                {t("Open full booking form ↗")}
              </button>
              <label>
                <input
                  type="checkbox"
                  checked={always}
                  onChange={(e) => {
                    setAlways(e.target.checked)
                    setPreferFull(viewer, e.target.checked)
                  }}
                />{" "}
                {t("Always open the full form")}
              </label>
              <output aria-live="polite" className="ms-auto font-semibold">
                {totalHome != null &&
                  [
                    ...Array.from(foreignTotals, ([code, total]) => currencyText(code, total, loc.locale)),
                    currencyText(home, totalHome, loc.locale),
                  ].join(" · ")}
              </output>
              <button disabled={busy} onClick={onClose}>
                {t("Cancel")}
              </button>
              <button
                className="bg-accent-fill text-on-solid"
                disabled={busy || !!blocked || split.missing || rows.length !== s.rooms.length}
                aria-label={t(s.mode === "Confirm" ? "Confirm booking" : s.mode)}
                onClick={submit}
              >
                {t(s.mode)}
              </button>
            </footer>
          </>
        )}
      </div>
    </div>
  )
}
