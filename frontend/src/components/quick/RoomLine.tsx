import { useEffect, useRef, useState, type ReactNode } from "react"
import { call, getCurrentProperty } from "../../lib/api"
import { useT } from "../../lib/i18n"
import {
  isMatchingRatePreview,
  lineRateChange,
  resolveMealPlanForRatePlan,
  publishedHomeRate,
  restrictionApprovalKey,
  type Line,
  type Stay,
  type Options,
  type Preview,
  type PriceCurrency,
  type QuickQuote,
} from "../../lib/quickReservation"
import { useLocale } from "../../lib/money"
import {
  roomNeedsSupervisor,
  roomReadinessTone,
  sortRoomsByReadiness,
  type RoomReadinessRoom,
} from "../../lib/roomReadiness"
import { useRateOptions } from "../RateOptions"
import { TariffNight, formatFxRate, tariffDate } from "../ContractTariff"
import SupervisorSignOff from "../SupervisorSignOff"
import CurrencyRateField from "./CurrencyRateField"

export function RoomDiscountOverride({ active, toggle, children, roomLabel }: {
  roomLabel?: string
  active: boolean
  toggle: () => void
  children: ReactNode
}) {
  const { t } = useT()
  return <div className="w-full">
    <button type="button" aria-expanded={active} onClick={toggle}>
      {roomLabel ? roomLabel + " · " + t("Discount") : t("Override room discount")}
    </button>
    {active && children}
  </div>
}

export default function RoomLine({
  line,
  stay,
  options,
  currencies,
  home,
  change,
  remove,
  quote,
  changeStay,
  quoted,
  lastPreview,
  rememberedMeal,
}: {
  line: Line
  stay: Stay
  options: Options | null
  currencies: PriceCurrency[]
  home: string
  change: (patch: Partial<Line>) => void
  remove: () => void
  quote?: QuickQuote
  changeStay: (patch: Partial<Stay>) => void
  quoted: boolean
  rememberedMeal?: Record<number, string>
  lastPreview?: Preview
}) {
  const { t, tn } = useT()
  const loc = useLocale()
  const localMeals = useRef<Record<number, string>>({})
  const mealRule = resolveMealPlanForRatePlan(options, line.rate_plan, line.meal_plan)
  const changeRate = (name: string) => change(lineRateChange(options, line, name, rememberedMeal ?? localMeals.current))
  const dated = useRateOptions({
    roomType: line.room_type,
    checkIn: stay.check_in_date,
    checkOut: stay.check_out_date,
    adults: line.adults,
    children: line.children,
    mealPlan: line.meal_plan,
    ratePlan: line.rate_plan,
    company: stay.company,
    travelAgent: stay.travel_agent,
  })
  const preview = quote?.fixed_rate
  const discount = quote?.discount_governance
  const comp = quote?.comp_governance
  const restriction = quote?.restriction
  const approvalKey = restrictionApprovalKey(getCurrentProperty(), stay, line, restriction)
  const deskOverride = restriction?.can_override_restrictions ??
    (restriction?.approval_waived_by_policy || dated.data?.can_override_restrictions)
  const restrictionNeedsManager = restriction?.needs_supervisor ?? !deskOverride
  const restrictionManagers = restriction?.supervisors ?? dated.data?.restriction_supervisors ?? []
  const plan = dated.data?.plans?.find((p) => p.name === line.rate_plan)
  const readinessPolicy =
    options?.property?.checkin_room_readiness ?? options?.checkin_room_readiness ?? "Warn only"
  const requiresInspection = Boolean(
    options?.property?.requires_inspection ?? options?.requires_inspection,
  )
  const [rooms, setRooms] = useState<RoomReadinessRoom[]>([])
  useEffect(() => {
    let live = true
    setRooms([])
    if (
      line.room_type &&
      stay.check_in_date &&
      stay.check_out_date &&
      stay.check_out_date >= stay.check_in_date
    )
      call<RoomReadinessRoom[]>("kamra.api.available_rooms", {
        property: getCurrentProperty(),
        room_type: line.room_type,
        ready_now: stay.mode === "Walk-in" ? 1 : undefined,
        for_assignment: 1,
        check_in_date: stay.check_in_date,
        check_out_date: stay.check_out_date,
      })
        .then((list) => {
          if (live) setRooms(sortRoomsByReadiness(list ?? [], requiresInspection))
        })
        .catch(() => {})
    return () => {
      live = false
    }
  }, [line.room_type, stay.check_in_date, stay.check_out_date, stay.mode, requiresInspection])
  const selectedRoom = rooms.find((r) => r.name === line.room)
  const selectedStatus = selectedRoom?.housekeeping_status ?? line.roomStatus ?? null
  const dirtyWalkInNeedsSupervisor =
    stay.mode === "Walk-in" &&
    Boolean(line.room) &&
    roomNeedsSupervisor(selectedStatus, readinessPolicy, requiresInspection)
  useEffect(() => {
    if (selectedRoom?.housekeeping_status && line.roomStatus !== selectedRoom.housekeeping_status) {
      change({ roomStatus: selectedRoom.housekeeping_status })
    }
  }, [selectedRoom?.housekeeping_status, line.roomStatus, change])
  return (
    <section className="rounded-lg border border-line p-2">
      <div className="quick-grid">
        <label>
          {t("Room type")}
          <select
            aria-label={t("Room type")}
            value={line.room_type}
            onChange={(e) =>
              change({
                room_type: e.target.value,
                room: "",
                roomStatus: undefined,
                dirtyRoomReason: "",
                dirtyRoomSupervisor: "",
                dirtyRoomPin: "",
              })
            }
          >
            {options?.room_types?.map((r) => (
              <option key={r.name} value={r.name}>
                {r.room_type_name}
              </option>
            ))}
          </select>
        </label>
        <label>
          <span>{t("Rate plan")}</span>
          <select
            aria-label={t("Rate plan")}
            value={line.rate_plan}
            onChange={(e) => changeRate(e.target.value)}
          >
            <option />
            {options?.rate_plans?.map((r) => (
              <option key={r.name} value={r.name}>
                {r.rate_plan_name}
              </option>
            ))}
          </select>
        </label>
        <label>
          {t("Meal plan")}
          <select
            aria-label={t("Meal plan")}
            disabled={mealRule.locked}
            value={mealRule.mealPlan}
            onChange={(e) => change({ meal_plan: e.target.value })}
          >
            <option />
            {mealRule.locked && mealRule.mealPlan && !options?.meal_plans?.some(m => m.name === mealRule.mealPlan) &&
              <option value={mealRule.mealPlan}>{mealRule.mealPlan}</option>}
            {options?.meal_plans?.map((r) => (
              <option key={r.name} value={r.name}>
                {r.label}
              </option>
            ))}
          </select>
          {mealRule.locked && <small className="text-muted-ink">{t(mealRule.hint)}</small>}
        </label>
        {(stay.mode === "Walk-in" || line.room || options?.assign_room_on_booking) && (
          <label>
            {t("Room")}
            <select
              aria-label={t("Room")}
              value={line.room}
              onChange={(e) => {
                const nextRoom = rooms.find((r) => r.name === e.target.value)
                const nextStatus = nextRoom?.housekeeping_status ?? undefined
                const nextNeedsSup =
                  stay.mode === "Walk-in" &&
                  roomNeedsSupervisor(nextStatus, readinessPolicy, requiresInspection)
                change({
                  room: e.target.value,
                  roomStatus: nextStatus,
                  ...(nextNeedsSup
                    ? {}
                    : { dirtyRoomReason: "", dirtyRoomSupervisor: "", dirtyRoomPin: "" }),
                })
              }}
            >
              <option />
              {line.room && !rooms.some((r) => r.name === line.room) && (
                <option value={line.room}>{line.room}</option>
              )}
              {rooms.map((r) => {
                const statusLabel = r.housekeeping_status ? t(r.housekeeping_status) : ""
                const supLabel =
                  stay.mode === "Walk-in" &&
                  roomNeedsSupervisor(r.housekeeping_status, readinessPolicy, requiresInspection)
                    ? ` · ${t("Needs supervisor")}`
                    : ""
                return (
                  <option key={r.name} value={r.name}>
                    {`${r.room_number}${statusLabel ? ` · ${statusLabel}` : ""}${supLabel}`}
                  </option>
                )
              })}
            </select>
          </label>
        )}
        {(["adults", "children"] as const).map((k) => (
          <label key={k}>
            {t(k === "adults" ? "Adults" : "Children")}
            <input
              type="number"
              min={k === "adults" ? 1 : 0}
              value={line[k]}
              onChange={(e) => change({ [k]: Number(e.target.value) })}
            />
          </label>
        ))}
      </div>
      {selectedRoom?.housekeeping_status && (
        <div className="mt-2 flex flex-wrap items-center gap-2 text-xs">
          <span
            className={`inline-flex items-center rounded-full border px-2 py-0.5 font-semibold ${roomReadinessTone(selectedRoom.housekeeping_status, requiresInspection)}`}
          >
            {t(selectedRoom.housekeeping_status)}
          </span>
          {dirtyWalkInNeedsSupervisor && (
            <span className="inline-flex items-center rounded-full border border-warning-line bg-warning-subtle px-2 py-0.5 font-semibold text-warning-ink">
              {t("Needs supervisor")}
            </span>
          )}
        </div>
      )}
      {dirtyWalkInNeedsSupervisor && (
        <div className="mt-2 space-y-2 rounded-lg border border-warning-line bg-warning-subtle/40 p-2">
          <label className="text-xs">
            {t("Dirty room override reason")}
            <input
              aria-label={t("Dirty room override reason")}
              value={line.dirtyRoomReason || ""}
              onChange={(e) => change({ dirtyRoomReason: e.target.value })}
            />
          </label>
          <SupervisorSignOff
            reason={t("Supervisor approval to check into a room that isn't ready")}
            supervisors={options?.room_readiness_supervisors ?? []}
            supervisor={line.dirtyRoomSupervisor || ""}
            pin={line.dirtyRoomPin || ""}
            onSupervisor={(dirtyRoomSupervisor) => change({ dirtyRoomSupervisor })}
            onPin={(dirtyRoomPin) => change({ dirtyRoomPin })}
          />
        </div>
      )}
      {quoted && plan?.tariff && !line.fixed_rate && (() => {
        const tariffForeign = Boolean(
          plan.tariff.currency &&
            home &&
            plan.tariff.currency.trim().toUpperCase() !== home.trim().toUpperCase(),
        )
        const tariffCurrencyRow = tariffForeign
          ? currencies.find(
              (c) =>
                c.currency.trim().toUpperCase() === plan.tariff!.currency.trim().toUpperCase() &&
                c.status === "Available",
            )
          : undefined
        const tariffStaleDate = tariffCurrencyRow?.rate_date ?? tariffCurrencyRow?.date ?? null
        const showTariffStale = Boolean(
          tariffForeign &&
            tariffCurrencyRow?.stale &&
            tariffCurrencyRow.age_days != null &&
            Number.isFinite(tariffCurrencyRow.age_days) &&
            tariffStaleDate,
        )
        return (
          <div className="mt-2 space-y-1.5 text-xs">
            <div className="flex flex-wrap items-center gap-2 text-secondary-ink">
              <span className="font-medium text-ink">{t("Rates for these dates")}</span>
              {tariffForeign && plan.tariff.fx_rate ? (
                <span>
                  {t("Published rate: 1 {foreign} = {rate} {home}", {
                    foreign: plan.tariff.currency,
                    rate: formatFxRate(plan.tariff.fx_rate, loc.locale),
                    home,
                  })}
                </span>
              ) : null}
              {showTariffStale && tariffStaleDate && tariffCurrencyRow?.age_days != null && (
                <span
                  data-fx-stale-badge
                  role="status"
                  className="inline-flex items-center rounded-full border border-warning-line bg-warning-subtle px-2 py-0.5 text-xs font-semibold text-warning-ink"
                >
                  {tn(
                    tariffCurrencyRow.age_days,
                    "Rate from {date} ({n} day old)",
                    "Rate from {date} ({n} days old)",
                    { date: tariffDate(tariffStaleDate, loc.locale) },
                  )}
                </span>
              )}
              {loc.tax_basis?.inclusive ? <span>{t("Includes {tax}", { tax: loc.tax_basis.label })}</span> : null}
            </div>
            <div
              data-rate-plan-list
              className="flex max-h-36 flex-wrap gap-1.5 overflow-y-auto rounded-lg border border-line bg-canvas/50 p-1.5"
            >
              {dated.data?.plans
                .filter((p) => p.available && p.tariff)
                .map((p) => {
                  const selected = p.name === line.rate_plan
                  const restrictedPlan = Boolean(p.restricted || p.sellable === false)
                  return (
                    <button
                      key={p.name}
                      type="button"
                      aria-pressed={selected}
                      title={restrictedPlan ? p.restriction_reason || t("Restricted") : undefined}
                      className={
                        "inline-flex flex-wrap items-center gap-1 rounded-md border px-2 py-1 text-start text-xs transition " +
                        (selected
                          ? "border-accent-control bg-accent-subtle font-medium text-accent-ink"
                          : restrictedPlan
                            ? "border-warning-line bg-warning-subtle/40 text-secondary-ink hover:border-warning-line-strong"
                            : "border-line bg-surface text-secondary-ink hover:border-control hover:text-ink")
                      }
                      onClick={() => changeRate(p.name)}
                    >
                      <span>{p.label}</span>
                      <TariffNight tariff={p.tariff} agreed_rate={p.agreed_rate} />
                      {restrictedPlan && (
                        <span className="rounded bg-warning-subtle px-1 text-[11px] font-semibold text-warning-ink">
                          {t("Restricted")}
                        </span>
                      )}
                    </button>
                  )
                })}
            </div>
          </div>
        )
      })()}
      <CurrencyRateField
        {...{ line, currencies, home, change }}
        preview={
          preview ??
          (line.fixed_rate && isMatchingRatePreview(lastPreview, line.fixed_rate.currency, line.fixed_rate)
            ? lastPreview
            : undefined)
        }
        inclusive={options?.rates_include_tax ?? loc.rates_include_tax}
        taxBasis={options?.tax_basis !== undefined ? options.tax_basis : quote?.tax_basis}
        publishedRate={publishedHomeRate({
          home,
          quote,
          lastPreview,
          datedPlan: plan,
          datedNights: dated.data?.nights,
          roomTypeBasePrice: options?.room_types?.find((r) => r.name === line.room_type)?.base_price,
        })}
        raiseLimit={options?.desk_rate_raise_limit_pct ?? preview?.raise_limit_pct}
        rateVarianceConfirmPct={options?.rate_variance_confirm_pct}
        canSetRate={options?.can_set_rate}
        reasons={options?.fixed_rate_reason_codes}
      />
      {(comp?.approval_waived_by_policy ||
        discount?.approval_waived_by_policy ||
        restriction?.approval_waived_by_policy) && (
        <span className="rounded bg-success-subtle px-2 text-success-ink">
          {t("Approval waived by property policy")}
        </span>
      )}
      {comp?.require_employee_beneficiary && stay.rooms.length === 1 && (
        <label>
          {t("Staff beneficiary")}
          <input
            value={stay.staff_beneficiary}
            onChange={(e) => changeStay({ staff_beneficiary: e.target.value })}
          />
        </label>
      )}
      {comp?.needs_supervisor && (
        <SupervisorSignOff
          reason={t("Complimentary rate approval")}
          supervisors={comp.supervisors ?? []}
          supervisor={stay.compSupervisor}
          pin={stay.compPin}
          onSupervisor={(compSupervisor) => changeStay({ compSupervisor })}
          onPin={(compPin) => changeStay({ compPin })}
        />
      )}
      {discount?.needs_supervisor && (
        <SupervisorSignOff
          reason={t("Discount approval")}
          supervisors={discount.supervisors ?? []}
          supervisor={line.supervisor}
          pin={line.pin}
          onSupervisor={(supervisor) => change({ supervisor })}
          onPin={(pin) => change({ pin })}
        />
      )}
      {restriction && !restriction.allowed && (
        <div>
          <p className="text-warning-ink">{t(restriction.summary)}</p>
          {stay.rooms.length === 1 &&
            (deskOverride || restrictionManagers.length > 0 || restriction.needs_supervisor) && (
              <>
                <label>
                  {t("Restriction override reason")}
                  <input
                    value={line.restrictionReason || ""}
                    onChange={(e) =>
                      change({
                        restrictionReason: e.target.value,
                        restrictionKey: undefined,
                      })
                    }
                  />
                </label>
                {restrictionNeedsManager && (
                  <SupervisorSignOff
                    supervisors={restrictionManagers}
                    supervisor={line.restrictionUser || ""}
                    pin={line.restrictionPin || ""}
                    onSupervisor={(restrictionUser) => change({ restrictionUser, restrictionKey: undefined })}
                    onPin={(restrictionPin) => change({ restrictionPin, restrictionKey: undefined })}
                  />
                )}
                <button
                  disabled={
                    !line.restrictionReason?.trim() ||
                    (restrictionNeedsManager &&
                      !(
                        line.restrictionPin?.trim() &&
                        restrictionManagers.some((m) => m.user === line.restrictionUser)
                      ))
                  }
                  onClick={() => change({ restrictionKey: approvalKey })}
                >
                  {t("Approve restriction override")}
                </button>
              </>
            )}
        </div>
      )}
      {stay.rooms.length > 1 && <button onClick={remove}>{t("Remove room")}</button>}
    </section>
  )
}
