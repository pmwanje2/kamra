import { useCallback, useEffect, useState } from "react"
import {
  BedDouble,
  Check,
  ChevronRight,
  LogIn,
  LogOut,
  Users,
  Wallet,
  ListChecks,
  PieChart,
  SlidersHorizontal,
  X,
} from "lucide-react"
import { Link, useNavigate, useLocation, useOutletContext } from "react-router-dom"
import {
  call,
  getCurrentProperty,
  getSnapshot,
  setHousekeepingStatus,
  type ReservationRow,
  type RoomRow,
  type Snapshot,
} from "../lib/api"
import { Badge } from "../components/ui/badge"
import { Button } from "../components/ui/button"
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "../components/ui/card"
import { StatCard } from "../components/ui/stat-card"
import { Avatar } from "../components/ui/avatar"
import { RoomMediaButton } from "../components/HkMedia"
import { cn, roomLabel, formatDate } from "../lib/utils"
import type { ShellContext } from "../AppShell"
import CheckInDialog from "../components/CheckInDialog"
import NoShowDialog from "../components/NoShowDialog"
import BookingRequests from "../components/BookingRequests"
import { serverError } from "../lib/resource"
import { cur, fmtAmount } from "../lib/money"
import { useT, t as translate, uiDateLocale } from "../lib/i18n"
import CheckOutDialog from "../components/CheckOutDialog"
import RoomDrawer, { type RoomTab } from "../components/RoomDrawer"
import RoomChangeDialog from "../components/RoomChangeDialog"
import CustomizeToday from "../components/CustomizeToday"
import OpenTasksCard from "../components/OpenTasksCard"
import {
  cachedLayout,
  DEFAULT_TODAY_LAYOUT,
  getTodayLayout,
  type TodayLayout,
  type TodayLayoutInfo,
  type WidgetId,
} from "../lib/rooms"

// the menu's status buttons, in the board's colours and workflow order
const HK_CHOICES: { status: RoomRow["housekeeping_status"]; label: string; tone: string }[] = [
  { status: "Dirty", label: "Dirty", tone: "border-warning-line-strong bg-warning-subtle text-warning-ink hover:bg-warning-muted dark:border-amber-500/40 dark:bg-amber-950/30 dark:text-amber-100" },
  { status: "Pickup", label: "Pickup", tone: "border-indigo-line-strong bg-indigo-subtle text-indigo-ink hover:bg-indigo-muted dark:border-indigo-500/40 dark:bg-indigo-950/30 dark:text-indigo-100" },
  { status: "Clean", label: "Clean", tone: "border-success-line-strong bg-success-subtle text-success-ink hover:bg-success-muted dark:border-emerald-500/40 dark:bg-emerald-950/30 dark:text-emerald-100" },
  { status: "Inspected", label: "Inspected", tone: "border-info-line-strong bg-info-subtle text-info-ink hover:bg-info-muted dark:border-sky-500/40 dark:bg-sky-950/30" },
  { status: "Out of Service", label: "Out of Service", tone: "border-notice-line-strong bg-notice-subtle text-notice-ink hover:bg-notice-muted dark:border-orange-500/40 dark:bg-orange-950/30 dark:text-orange-100" },
  { status: "Out of Order", label: "Out of order", tone: "border-danger-line-strong bg-danger-subtle text-danger-ink hover:bg-danger-muted dark:border-rose-500/40 dark:bg-rose-950/30 dark:text-rose-100" },
]

const hkTone: Record<RoomRow["housekeeping_status"], string> = {
  Clean: "border-success-line-strong bg-success-subtle text-success-ink dark:border-emerald-500/40 dark:bg-emerald-950/30 dark:text-emerald-100",
  Pickup: "border-indigo-line-strong bg-indigo-subtle text-indigo-ink dark:border-indigo-500/40 dark:bg-indigo-950/30 dark:text-indigo-100",
  Inspected: "border-info-line-strong bg-info-subtle text-info-ink dark:border-sky-500/40 dark:bg-sky-950/30",
  Ready: "border-teal-400 bg-teal-subtle text-teal-ink dark:border-teal-500/40 dark:bg-teal-950/30 dark:text-teal-100",
  Dirty: "border-warning-line-strong bg-warning-subtle text-warning-ink dark:border-amber-500/40 dark:bg-amber-950/30 dark:text-amber-100",
  "Out of Service": "border-notice-line-strong bg-notice-subtle text-notice-ink dark:border-orange-500/40 dark:bg-orange-950/30 dark:text-orange-100",
  "Out of Order": "border-danger-line-strong bg-danger-subtle text-danger-ink dark:border-rose-500/40 dark:bg-rose-950/30 dark:text-rose-100",
}

const inr0 = (n: number) => fmtAmount(n)

/** Group rooms held but not picked up: a lighter step of the brand ramp. */
const HELD_SHADE = "color-mix(in oklab, var(--color-brand-600) 35%, var(--color-brand-50))"

/** One night on the books: kamra.dashboards.occupancy_forecast. */
interface ForecastDay {
  date: string
  booked: number
  rooms_occupied?: number
  /** group block rooms not yet picked up (released blocks left out) */
  held: number
  available: number
  occupancy_pct: number
  occupancy_with_holds_pct: number
}

/** Server roll-up of the forecast (kamra.dashboards.forecast_summary). */
interface ForecastSummary {
  spans: { days: number; occupancy_pct: number }[]
  weeks: {
    week_of: string
    booked: number
    rooms_occupied: number
    held: number
    occupancy_pct: number
  }[]
}

/** The next 90 nights as a heat strip (one cell a night, darker = fuller),
 * with server-computed 30/60/90 day averages and a weekly table for screen
 * readers. Rooms only: the desk sees it, so no money. */
function OccupancyForecast({
  days,
  summary: forecastSummary,
}: {
  days: ForecastDay[]
  summary?: ForecastSummary | null
}) {
  const { t } = useT()
  const fmt = (d: string, o: Intl.DateTimeFormatOptions) =>
    new Date(d + "T00:00:00").toLocaleDateString(uiDateLocale(undefined), o)
  const spans = forecastSummary?.spans ?? []
  const weeks = forecastSummary?.weeks ?? []
  // sequential, one hue: the brand ramp from its light end to its dark end
  // (both flip with the theme, so the fuller night always has more contrast)
  const fill = (pct: number) =>
    `color-mix(in oklab, var(--color-brand-700) ${Math.max(6, Math.min(100, pct))}%, var(--color-brand-50))`
  // booked fills from the bottom; group holds sit on top in a lighter shade
  const stack = (d: ForecastDay) => {
    const b = d.occupancy_pct
    const h = d.occupancy_with_holds_pct
    return `linear-gradient(to top, ${fill(b)} ${b}%, ${HELD_SHADE} ${b}% ${h}%, var(--color-brand-50) ${h}%)`
  }
  const cols = { gridTemplateColumns: `repeat(${days.length}, minmax(0, 1fr))` }
  const summary = spans.map((s) => t("{n} days {pct}%", { n: s.days, pct: s.occupancy_pct })).join(", ")
  return (
    <div className="rounded-lg border border-line bg-surface px-3 py-2.5">
      <div className="mb-2 flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <div className="text-xs font-medium text-secondary-ink">
          {t("Occupancy on the books, next 90 days")}
        </div>
        <div className="flex gap-3 text-[11px] text-muted-ink">
          {spans.map((s) => (
            <span key={s.days}>
              {t("{n} days", { n: s.days })}{" "}
              <span className="font-semibold tabular-nums text-ink">{s.occupancy_pct}%</span>
            </span>
          ))}
        </div>
      </div>
      <div
        role="img"
        aria-label={t("Occupancy on the books: {summary}", { summary })}
        className="grid gap-px"
        style={cols}
      >
        {days.map((d) => (
          <div
            key={d.date}
            className="h-6 rounded-[2px]"
            style={{ background: stack(d) }}
            title={t(
              "{date}: {booked} booked, {held} held for groups, of {total} rooms ({pct}%, {pctHolds}% with holds)",
              {
                date: fmt(d.date, { weekday: "short", day: "numeric", month: "short" }),
                booked: d.booked,
                held: d.held,
                total: d.booked + d.held + d.available,
                pct: d.occupancy_pct,
                pctHolds: d.occupancy_with_holds_pct,
              },
            )}
          />
        ))}
      </div>
      <div aria-hidden className="mt-1 grid text-[10px] text-muted-ink" style={cols}>
        {days.map((d, i) => (
          <div key={d.date} className="whitespace-nowrap">
            {i === 0 || d.date.endsWith("-01") ? fmt(d.date, { month: "short" }) : ""}
          </div>
        ))}
      </div>
      <div className="mt-1 flex gap-3 text-[10px] text-muted-ink">
        <span className="flex items-center gap-1">
          <span aria-hidden className="size-2 rounded-[2px] bg-accent-fill-hover" />
          {t("Booked")}
        </span>
        <span className="flex items-center gap-1">
          <span aria-hidden className="size-2 rounded-[2px]" style={{ background: HELD_SHADE }} />
          {t("Held for groups")}
        </span>
      </div>
      <details className="mt-1 text-[11px] text-muted-ink">
        <summary className="cursor-pointer select-none">{t("By week")}</summary>
        <table className="mt-1 w-full tabular-nums">
          <thead>
            <tr className="text-muted-ink">
              <th className="py-0.5 text-start font-medium">{t("Week of")}</th>
              <th className="py-0.5 text-end font-medium">{t("Room nights booked")}</th>
              <th className="py-0.5 text-end font-medium">{t("Held for groups")}</th>
              <th className="py-0.5 text-end font-medium">{t("Occ %")}</th>
            </tr>
          </thead>
          <tbody>
            {weeks.map((w) => (
              <tr key={w.week_of} className="text-secondary-ink">
                <td className="py-0.5">{fmt(w.week_of, { day: "numeric", month: "short" })}</td>
                <td className="py-0.5 text-end">{w.booked}</td>
                <td className="py-0.5 text-end">{w.held}</td>
                <td className="py-0.5 text-end">{w.occupancy_pct}%</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </div>
  )
}

/** Paid / due / unpaid at a glance - the folio is the source of truth,
 * this chip just saves the trip to Billing. */
function PaymentChip({ row }: { row: ReservationRow }) {
  const { t } = useT()
  const paid = Number(row.paid_total ?? 0)
  const due = Number(row.balance_due ?? 0)
  if (row.balance_warning) return <Badge tone="amber">{row.balance_warning}</Badge>
  if (due <= 0 && paid > 0) return <Badge tone="green">{t("Paid")}</Badge>
  if (paid > 0)
    return (
      <Badge tone="amber">
        {cur()}
        {inr0(due)} {t("due")}
      </Badge>
    )
  if (due > 0) return <Badge tone="zinc">{t("Unpaid")}</Badge>
  return null
}

function SourceBadge({ row }: { row: ReservationRow }) {
  const { t } = useT()
  if (row.source === "AI Agent") return <Badge tone="brand">{t("AI Agent")}</Badge>
  if (row.source === "OTA")
    return <Badge tone="indigo">{row.channel || t("OTA")}</Badge>
  return <Badge tone="zinc">{t(row.source)}</Badge>
}

// Illustrative micro-trend for the KPI sparklines until a history endpoint
// lands; the headline value itself is always real.
const mkTrend = (n: number, up = true) =>
  Array.from({ length: 8 }, (_, i) => {
    const b = Math.max(1, Math.abs(n))
    const t = i / 7
    return b * (0.78 + (up ? t : 1 - t) * 0.3 + Math.sin(i * 1.6) * 0.05)
  })

function ReservationList(props: {
  rows: ReservationRow[]
  empty: string
  action: (row: ReservationRow) => React.ReactNode
}) {
  const { t } = useT()
  if (props.rows.length === 0) {
    return <p className="px-1 py-3 text-sm text-muted-ink">{translate(props.empty)}</p>
  }
  return (
    <ul className="divide-y divide-line-subtle">
      {props.rows.map((row) => (
        <li key={row.name} className="flex items-center gap-3 py-2.5">
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <span className="truncate text-sm font-medium">
                {row.guest_name}
              </span>
              <SourceBadge row={row} />
              <PaymentChip row={row} />
              {row.pre_checked_in && (
                <Badge tone="green">{t("Pre-checked-in")}</Badge>
              )}
            </div>
            <div className="mt-0.5 text-xs text-muted-ink">
              {row.room
                ? t("Room {n}", { n: roomLabel(row) })
                : t("Unassigned")}{" "}
              · {t("{n} night{s}", { n: row.nights, s: row.nights === 1 ? "" : "s" })} ·{" "}
              {t("{n} ad", { n: row.adults })}
              {row.children ? translate(" + {v0} ch", { v0: String(row.children) }) : ""}
              {row.eta && translate(" · ETA {v0}", { v0: String(row.eta) })}
              {row.booked_by_name && (
                <span
                  title={
                    ((row.booked_by_phone
                      ? `${row.booked_by_phone} · `
                      : "") +
                    t("send links & updates to: {pref}", {
                      pref: translate(row.contact_preference ?? "Booker"),
                    }))
                  }
                >
                  {" "}
                  · {t("via {name}", { name: row.booked_by_name })}
                  {row.booker_relation ? ` (${translate(row.booker_relation)})` : ""}
                </span>
              )}
              {row.status === "Confirmed" && (
                <Link
                  to={`/grc/${encodeURIComponent(row.name)}`}
                  className="ml-2 font-medium text-accent-ink hover:underline"
                  onClick={(e) => e.stopPropagation()}
                >
                  {t("GRC")}
                </Link>
              )}
              {row.status === "Confirmed" &&
                row.precheckin_status !== "Submitted" && row.precheckin_status !== "Verified" &&
                row.precheckin_token && (
                  <button
                    className="ml-2 font-medium text-accent-ink hover:underline"
                    onClick={(e) => {
                      e.stopPropagation()
                      navigator.clipboard.writeText(
                        `${window.location.origin}/checkin/${row.precheckin_token}`,
                      )
                    }}
                    title={
                      (row.contact_preference === "Booker" && row.booked_by_name
                        ? t("Copy the self check-in link - send to the booker, {name}{phone}", {
                            name: row.booked_by_name,
                            phone: row.booked_by_phone ? ` (${row.booked_by_phone})` : "",
                          })
                        : row.contact_preference === "Both" && row.booked_by_name
                          ? t("Copy the self check-in link - send to the guest and the booker ({name})", {
                              name: row.booked_by_name,
                            })
                          : t("Copy the self check-in link - send to the guest"))
                    }
                  >
                    {t("copy check-in link")}
                  </button>
                )}
            </div>
          </div>
          {props.action(row)}
        </li>
      ))}
    </ul>
  )
}

// Rooms saved without a floor still need a row on the board, or they
// silently vanish from Today. They group under this key.
const NO_FLOOR = "__none__"

function ordinalFloor(
  f: string,
  t: (s: string, vars?: Record<string, string | number>) => string,
  lang: string,
) {
  if (f === NO_FLOOR) return t("Unassigned floor")
  const n = Number(f)
  // a named floor ("Garden wing", "Mezzanine") shows as the hotel wrote it
  if (Number.isNaN(n)) return f
  // English ordinals ("1st") only read right in English
  if (!lang.startsWith("en")) return t("{n} Floor", { n })
  const s = ["th", "st", "nd", "rd"]
  const v = n % 100
  return t("{n}{ord} Floor", { n, ord: s[(v - 20) % 10] || s[v] || s[0] })
}

function relDay(
  dateStr: string,
  t: (s: string, vars?: Record<string, string | number>) => string,
  today?: string,
) {
  if (!today) return formatDate(dateStr)
  const base = Date.parse(today + "T00:00:00Z")
  const d = Math.round(
    (Date.parse(dateStr + "T00:00:00Z") - base) / 86_400_000,
  )
  if (d < 0) return t("Overdue")
  if (d === 0) return t("Today")
  if (d === 1) return t("Tomorrow")
  return t("In {n} days", { n: d })
}

function InHouseTable({
  rows,
  today,
}: {
  rows: ReservationRow[]
  today?: string
}) {
  const { t } = useT()
  const navigate = useNavigate()
  if (!rows.length) {
    return (
      <p className="px-1 py-3 text-sm text-muted-ink">
        {t("Nobody is checked in right now.")}
      </p>
    )
  }
  return (
    <>
    {/* phones: one card per guest, nothing to scroll sideways */}
    <ul className="divide-y divide-line-subtle sm:hidden">
      {rows.map((row) => {
        const due = Number(row.balance_due ?? 0)
        return (
          <li key={row.name}>
            <button
              type="button"
              onClick={() => navigate(`/grc/${row.name}`)}
              className="flex w-full items-center gap-3 py-3 text-start"
            >
              <Avatar name={row.guest_name} />
              <span className="min-w-0 flex-1">
                <span className="block truncate font-medium text-ink">{row.guest_name}</span>
                <span className="block text-xs text-muted-ink">
                  {row.room ? t("Room {room}", { room: roomLabel(row) }) : t("No room yet")}
                  {" · "}
                  {t("Leaves {when}", { when: relDay(row.check_out_date, t, today) })}
                </span>
              </span>
              {row.balance_warning ? <Badge tone="amber">{row.balance_warning}</Badge> : due > 0 ? (
                <span className="shrink-0 tabular-nums text-sm text-warning-ink">
                  {cur()}
                  {inr0(due)} {t("Due")}
                </span>
              ) : (
                <span className="shrink-0 tabular-nums text-sm text-muted-ink">{cur()}0</span>
              )}
            </button>
          </li>
        )
      })}
    </ul>
    <div className="hidden overflow-x-auto sm:block">
      <table className="w-full min-w-[560px] text-sm">
        <thead>
          <tr className="text-start text-[11px] font-medium uppercase tracking-wider text-muted-ink">
            <th className="pb-2 ps-1 font-medium">{t("Guest")}</th>
            <th className="pb-2 font-medium">{t("Room")}</th>
            <th className="pb-2 font-medium">{t("Source")}</th>
            <th className="pb-2 font-medium">{t("Balance")}</th>
            <th className="pb-2 font-medium">{t("Stay")}</th>
            <th className="pb-2 pe-1 text-end font-medium">{t("Check-out")}</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-line-subtle">
          {rows.map((row) => {
            const due = Number(row.balance_due ?? 0)
            return (
              <tr
                key={row.name}
                onClick={() => navigate(`/grc/${row.name}`)}
                className="cursor-pointer hover:bg-canvas/70"
              >
                <td className="py-2.5 ps-1">
                  <div className="flex items-center gap-2.5">
                    <Avatar name={row.guest_name} />
                    <span className="font-medium text-ink">
                      {row.guest_name}
                    </span>
                  </div>
                </td>
                <td className="py-2.5 tabular-nums text-secondary-ink">
                  {row.room ? roomLabel(row) : t("No room yet")}
                </td>
                <td className="py-2.5">
                  <SourceBadge row={row} />
                </td>
                <td className="py-2.5">
                  {row.balance_warning ? <Badge tone="amber">{row.balance_warning}</Badge> : due > 0 ? (
                    <span className="inline-flex items-center gap-1.5 tabular-nums text-secondary-ink">
                      {cur()}
                      {inr0(due)}
                      <Badge tone="amber">{t("Due")}</Badge>
                    </span>
                  ) : (
                    <span className="tabular-nums text-muted-ink">{cur()}0</span>
                  )}
                </td>
                <td className="py-2.5 text-muted-ink">
                  {t("{n} night{s}", { n: row.nights, s: row.nights === 1 ? "" : "s" })} ·{" "}
                  {t("{n} adult{s}", { n: row.adults, s: row.adults === 1 ? "" : "s" })}
                </td>
                <td className="py-2.5 pe-1 text-end">
                  <div className="tabular-nums text-secondary-ink">
                    {formatDate(row.check_out_date)}
                  </div>
                  <div className="text-[11px] text-muted-ink">
                    {relDay(row.check_out_date, t, today)}
                  </div>
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
    </>
  )
}

export default function Today() {
  const { t, lang } = useT()
  const { refreshKey } = useOutletContext<ShellContext>()
  const navigate = useNavigate()
  const [snap, setSnap] = useState<Snapshot | null>(null)
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const [kpi, setKpi] = useState<any>(null)
  // revenue and occupancy only when the server sent them (it leaves them
  // out for the front desk: kamra.dashboards.FIGURE_ROLES)
  const figures = !!kpi && !kpi.figures_hidden
  const [busy, setBusy] = useState<string | null>(null)
  const [checkingIn, setCheckingIn] = useState<string | null>(null)
  const [markingNoShow, setMarkingNoShow] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [floor, setFloor] = useState("All")
  // the widget layout: last one seen paints first, the server copy wins
  const [layout, setLayout] = useState<TodayLayout>(
    () => cachedLayout() ?? DEFAULT_TODAY_LAYOUT,
  )
  const [layoutInfo, setLayoutInfo] = useState<TodayLayoutInfo | null>(null)
  const [customizing, setCustomizing] = useState(false)
  const property = getCurrentProperty({ confirmedOnly: true })
  useEffect(() => {
    if (!property) return
    let live = true
    getTodayLayout(property)
      .then((info) => {
        if (live && info && info.layout) {
          setLayoutInfo(info)
          setLayout(info.layout)
        }
      })
      .catch(() => {
        /* keep the cached / built-in layout */
      })
    return () => { live = false }
  }, [property])

  const refresh = useCallback(async () => {
    if (!property) return
    try {
      const [s, k] = await Promise.all([
        getSnapshot(),
        call("kamra.dashboards.property_dashboard", {
          property,
        }).catch(() => null),
      ])
      setSnap(s)
      setKpi(k)
      setError(null)
    } catch (e) {
      setError(serverError(e))
    }
  }, [property])

  useEffect(() => {
    refresh()
    // 60s when the tab is visible; pause entirely when hidden so hotel
    // Wi‑Fi is not burned by background polls (was 30s always-on).
    let id: ReturnType<typeof setInterval> | null = null
    const arm = () => {
      if (id) clearInterval(id)
      id = null
      if (document.visibilityState === "hidden") return
      id = setInterval(refresh, 60_000)
    }
    const onVis = () => {
      arm()
      if (document.visibilityState === "visible") void refresh()
    }
    arm()
    document.addEventListener("visibilitychange", onVis)
    return () => {
      if (id) clearInterval(id)
      document.removeEventListener("visibilitychange", onVis)
    }
  }, [refresh, refreshKey])

  // other screens (tape chart, command palette, a group companion) open
  // the check-out sheet here with navigate("/", { state: { checkout } })
  const location = useLocation()
  const [checkingOut, setCheckingOut] = useState<string | null>(null)
  const [roomMenu, setRoomMenu] = useState<string | null>(null)
  // Out of order takes a room off sale: the first tap asks, the second sets it
  const [confirmOoo, setConfirmOoo] = useState(false)
  useEffect(() => {
    setConfirmOoo(false)
    if (!roomMenu) return
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setRoomMenu(null) }
    window.addEventListener("keydown", onKey)
    return () => window.removeEventListener("keydown", onKey)
  }, [roomMenu])
  // the room panel from the Rooms screen, opened over Today
  const [roomPanel, setRoomPanel] = useState<{ room: string; tab?: RoomTab } | null>(null)
  const [moving, setMoving] = useState<{ res: string; number: string } | null>(null)
  const [panelKey, setPanelKey] = useState(0)
  useEffect(() => {
    const res = (location.state as { checkout?: string } | null)?.checkout
    if (res) {
      setCheckingOut(res)
      // a reload must not reopen it
      navigate(".", { replace: true, state: null })
    }
  }, [location.state, navigate])

  async function act(key: string, fn: () => Promise<unknown>) {
    setBusy(key)
    try {
      await fn()
      await refresh()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(null)
    }
  }

  // occupied over sellable rooms (out of order and categories left out of
  // occupancy excluded): read directly from the server's room_statistics rule
  type TonightPosition = { date: string; sold: number; sellable: number; occupancy_pct: number; day_use_rooms: number }
  type RoomDiscrepancies = { hk_occupied_without_stay: string[]; in_house_without_hk_occupied: string[] }
  const occNow = kpi?.occupancy_now
  const occupied = occNow ? Number(occNow.occupied) : 0
  const sellableN = occNow ? Number(occNow.sellable) : 0
  const occupancyPct = occNow ? Number(occNow.occupancy_pct) : 0
  const tonight: TonightPosition | null =
    (kpi as { tonight?: TonightPosition | null } | null)?.tonight
    ?? (snap as (Snapshot & { tonight?: TonightPosition | null }) | null)?.tonight
    ?? null
  const discrepancies: RoomDiscrepancies | null =
    (kpi as { room_discrepancies?: RoomDiscrepancies | null } | null)?.room_discrepancies
    ?? (snap as (Snapshot & { room_discrepancies?: RoomDiscrepancies | null }) | null)?.room_discrepancies
    ?? null
  const discrepancyRooms = Array.from(
    new Set([
      ...(discrepancies?.hk_occupied_without_stay ?? []),
      ...(discrepancies?.in_house_without_hk_occupied ?? []),
    ]),
  )
  const arrivalsN = snap?.arrivals.length ?? 0
  const departuresN = snap?.departures_due.length ?? 0
  const inhouseN = snap?.in_house.length ?? 0
  const revenue = Number(kpi?.revenue_today ?? 0)
  // Today's RevPAR (room revenue / rooms). MTD lives on statistics.revpar.
  const revpar = Number(kpi?.revpar ?? kpi?.statistics?.revpar ?? 0)
  const roomRevenueToday = Number(kpi?.room_revenue_today ?? 0)
  const tasksN = Number(kpi?.housekeeping?.open_tasks ?? 0)
  const overdueN = Number(kpi?.housekeeping?.overdue_tasks ?? 0)
  const allRooms = snap?.rooms ?? []
  const floorOf = (r: RoomRow) => (r.floor || "").trim() || NO_FLOOR
  const floors = Array.from(new Set(allRooms.map(floorOf))).sort((a, b) =>
    a === NO_FLOOR ? 1 : b === NO_FLOOR ? -1 : a.localeCompare(b, undefined, { numeric: true }),
  )
  const shownFloors = floor === "All" ? floors : [floor]
  const renderRoom = (room: RoomRow) => {
    const occupied = room.occupancy_status === "Occupied"
    const stay = occupied
      ? (snap?.in_house ?? []).find((r) => r.room === room.name)
      : undefined
    // a guest due in today who already has this room: the tile checks them in
    const arriving = !occupied
      ? (snap?.arrivals ?? []).find((r) => r.room === room.name)
      : undefined
    const item = "flex w-full items-center px-3 py-2.5 text-start hover:bg-canvas"
    const openRoom = (tab?: RoomTab) => {
      setRoomMenu(null)
      setRoomPanel({ room: room.name, tab })
    }
    const hasMedia = occupied || room.housekeeping_status === "Clean"
    const hasBalance = stay?.balance_due != null && Number(stay.balance_due) > 0
    return (
      <div key={room.name} className="relative">
        <button
          title={
            (stay
              ? t("{guest} · check out or open registration", { guest: stay.guest_name })
              : arriving
                ? t("{guest} arrives today · check in", { guest: arriving.guest_name })
                : t("Housekeeping: {status} · click to change", {
                    status: t(room.housekeeping_status),
                  }))
          }
          disabled={busy === room.name}
          aria-haspopup="menu"
          aria-expanded={roomMenu === room.name}
          // a click opens the menu, never changes a status by itself: one
          // stray tap used to mark a room Clean or Out of Order
          onClick={() => setRoomMenu((m) => (m === room.name ? null : room.name))}
          className={cn(
            "w-full cursor-pointer rounded-lg border px-2 pb-1.5 pt-2 text-start transition-transform",
            "hover:-translate-y-0.5 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus",
            occupied
              ? "border-accent-control bg-accent-fill-hover text-on-solid"
              : hkTone[room.housekeeping_status],
          )}
        >
          <div className="flex items-center justify-between">
            <span className="text-sm font-semibold">{room.room_number}</span>
            {occupied && <BedDouble className="size-3.5" aria-hidden />}
            {arriving && <LogIn className="size-3.5" aria-hidden />}
          </div>
          {/* room on the end side only when the photo button sits on this row */}
          <div className={cn(
            "mt-0.5 text-[10px] font-medium uppercase leading-tight tracking-wide opacity-85",
            hasMedia && !hasBalance && "pe-6",
          )}>
            {occupied ? t("Occupied") : arriving ? t("Arriving") : t(room.housekeeping_status)}
          </div>
          {/* ponytail: glance balance; drawer still has full money */}
          {hasBalance && (
            <div className={cn(
              "mt-0.5 text-[10px] font-semibold leading-tight tabular-nums",
              hasMedia && "pe-6",
            )}>
              {cur()}
              {inr0(stay!.balance_due ?? 0)} {t("due")}
            </div>
          )}
        </button>
        {hasMedia && (
          <RoomMediaButton room={room.name} />
        )}
        {roomMenu === room.name && (
          <>
            {/* a click anywhere outside closes it; dimmed on a phone */}
            <div className="fixed inset-0 z-30 bg-scrim/30 sm:z-10 sm:bg-transparent"
              aria-hidden onClick={() => setRoomMenu(null)} />
            <div
              role="menu"
              aria-label={t("Room {n}", { n: room.room_number })}
              className="fixed inset-x-4 bottom-4 z-40 overflow-hidden rounded-xl border border-line bg-surface text-base shadow-2xl sm:absolute sm:inset-x-auto sm:bottom-auto sm:start-0 sm:top-full sm:z-20 sm:mt-1 sm:w-64 sm:rounded-lg sm:text-sm sm:shadow-lg"
            >
              <div className="flex items-start gap-2 border-b border-line-subtle px-3 py-2.5">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className="font-semibold text-ink">{t("Room {n}", { n: room.room_number })}</span>
                    <span className={cn("rounded-full border px-2 py-0.5 text-[11px] font-medium",
                      occupied ? "border-accent-control bg-accent-fill-hover text-on-solid" : hkTone[room.housekeeping_status])}>
                      {occupied ? t("Occupied") : t(room.housekeeping_status)}
                    </span>
                  </div>
                  {(stay ?? arriving) && (
                    <p className="mt-0.5 truncate text-xs text-muted-ink">{(stay ?? arriving)!.guest_name}</p>
                  )}
                </div>
                <button className="-me-1 rounded p-1 text-muted-ink hover:bg-subtle hover:text-secondary-ink"
                  aria-label={t("Close")} onClick={() => setRoomMenu(null)}>
                  <X className="size-4" aria-hidden />
                </button>
              </div>
              {stay && (
                <div className="py-1">
                  <button role="menuitem" className={cn(item, "font-medium text-ink")}
                    onClick={() => { setRoomMenu(null); setCheckingOut(stay.name) }}>
                    {t("Check out")}
                  </button>
                  <button role="menuitem" className={cn(item, "text-secondary-ink")}
                    onClick={() => { setRoomMenu(null); navigate(`/reservations/${stay.name}`) }}>
                    {t("Extend stay")}
                  </button>
                  <button role="menuitem" className={cn(item, "text-secondary-ink")} onClick={() => openRoom("billing")}>
                    {t("Folio and billing")}
                  </button>
                  <button role="menuitem" className={cn(item, "text-secondary-ink")} onClick={() => openRoom("requests")}>
                    {t("Guest requests")}
                  </button>
                  <button role="menuitem" className={cn(item, "text-secondary-ink")} onClick={() => navigate(`/grc/${stay.name}`)}>
                    {t("Registration card")}
                  </button>
                </div>
              )}
              {arriving && (
                <div className="py-1">
                  <button role="menuitem" className={cn(item, "font-medium text-ink")}
                    onClick={() => { setRoomMenu(null); setCheckingIn(arriving.name) }}>
                    {t("Check in")}
                  </button>
                </div>
              )}
              {!occupied && (
                <div className={cn("px-3 pb-3 pt-2", arriving && "border-t border-line-subtle")}>
                  <p className="mb-2 text-[11px] font-medium uppercase tracking-wider text-muted-ink">
                    {t("Housekeeping status")}
                  </p>
                  <div className="grid grid-cols-2 gap-1.5">
                    {HK_CHOICES.map((c) => {
                      const current = c.status === room.housekeeping_status
                      const asking = c.status === "Out of Order" && confirmOoo
                      return (
                        <button key={c.status} role="menuitemradio" aria-checked={current}
                          disabled={current}
                          className={cn("flex min-h-10 items-center justify-center gap-1 rounded-lg border px-2 text-sm font-medium",
                            c.tone, current && "cursor-default ring-2 ring-ink/70 ring-offset-1",
                            asking && "bg-danger-fill text-on-solid hover:bg-danger-fill-hover")}
                          onClick={() => {
                            if (c.status === "Out of Order" && !confirmOoo) {
                              setConfirmOoo(true)
                              return
                            }
                            setRoomMenu(null)
                            void act(room.name, () => setHousekeepingStatus(room.name, c.status))
                          }}>
                          {current && <Check className="size-3.5" aria-hidden />}
                          {asking ? t("Tap again to confirm") : t(c.label)}
                        </button>
                      )
                    })}
                  </div>
                </div>
              )}
              <button role="menuitem" className={cn(item, "justify-between border-t border-line-subtle text-secondary-ink")}
                onClick={() => openRoom()}>
                {t("Room details")}
                <ChevronRight className="size-4 text-muted-ink rtl:rotate-180" aria-hidden />
              </button>
            </div>
          </>
        )}
      </div>
    )
  }
  // the old Front Desk dashboard's money row, folded into Today
  const outstanding = Number(kpi?.finance?.outstanding ?? 0)
  const moneyTiles: { label: string; value: string; to: string; tone?: string }[] = [
    { label: t("Collected today"), value: `${cur()}${inr0(Number(kpi?.collections_today ?? 0))}`, to: "/cashier/board" },
    { label: t("Outstanding"), value: `${cur()}${inr0(outstanding)}`, to: "/ledgers", tone: outstanding ? "text-warning-ink" : undefined },
    { label: t("Open folios"), value: String(kpi?.finance?.open_folios ?? 0), to: "/billing" },
    { label: t("ADR, month to date"), value: `${cur()}${inr0(Number(kpi?.statistics?.adr ?? 0))}`, to: "/dashboard" },
    { label: t("RevPAR, month to date"), value: `${cur()}${inr0(Number(kpi?.statistics?.revpar ?? 0))}`, to: "/dashboard" },
    { label: t("Occupancy, month to date"), value: `${kpi?.statistics?.mtd_occupancy_pct ?? 0}%`, to: "/reports/flash" },
  ]
  const hkRoom = kpi?.housekeeping?.room_status ?? {}
  const hkStats = [
    { label: t("Clean"), value: hkRoom.Clean ?? 0, dot: "bg-emerald-500" },
    { label: t("Pickup"), value: hkRoom.Pickup ?? 0, dot: "bg-indigo-500" },
    { label: t("Dirty"), value: hkRoom.Dirty ?? 0, dot: "bg-amber-500" },
    { label: t("Inspected"), value: hkRoom.Inspected ?? 0, dot: "bg-sky-500" },
    { label: t("Out of Service"), value: hkRoom["Out of Service"] ?? 0, dot: "bg-orange-500" },
    {
      label: t("Out of Order"),
      value: hkRoom["Out of Order"] ?? 0,
      dot: "bg-rose-500",
    },
  ]
  const hh = new Date().getHours()
  const greeting =
    hh < 12 ? t("Good morning") : hh < 17 ? t("Good afternoon") : t("Good evening")
  const prettyDate = snap?.date ? formatDate(snap.date) : ""

  // Today is a set of widgets; each person picks which show and in what
  // order (Customize). The built-in layout is the classic Today.
  const widgets: Record<WidgetId, React.ReactNode> = {
    kpis: (
      <div className="mb-6 space-y-3">
      <div className={cn("grid grid-cols-2 gap-3 md:grid-cols-3", figures ? "xl:grid-cols-6" : "xl:grid-cols-5")}>
        <StatCard
          icon={<LogIn className="size-4" />}
          label={t("Arrivals")}
          value={arrivalsN}
          spark={mkTrend(arrivalsN)}
          to="/in-house?tab=arrivals"
        />
        <StatCard
          icon={<LogOut className="size-4" />}
          label={t("Due today")}
          value={departuresN}
          spark={mkTrend(departuresN, false)}
          sparkColor="var(--color-warning-text)"
          to="/in-house?tab=departures"
        />
        <StatCard icon={<LogOut className="size-4" />} label={t("Overdue")} value={snap?.departures_overdue.length ?? 0} to="/in-house?tab=overdue" />
        <StatCard icon={<LogOut className="size-4" />} label={t("Checked out")} value={snap?.checked_out.length ?? 0} to="/in-house?tab=checked-out" />
        <StatCard
          icon={<Users className="size-4" />}
          label={t("In-house")}
          value={inhouseN}
          spark={mkTrend(inhouseN)}
          to="/in-house?tab=in-house"
        />
        <StatCard
          icon={<PieChart className="size-4" />}
          label={t("Occupied now")}
          to="/room-board"
          value={`${occupancyPct}%`}
          progress={occupancyPct}
          progressLabel={t("{occupied} of {total} rooms (sellable)", {
            occupied: occupied ?? 0,
            total: sellableN,
          })}
        />
        {tonight && (
          <StatCard
            icon={<BedDouble className="size-4" />}
            label={t("Tonight")}
            to="/tape"
            value={`${tonight.occupancy_pct}%`}
            progress={tonight.occupancy_pct}
            progressLabel={t("{occupied} of {total} rooms (sellable)", {
              occupied: tonight.sold,
              total: tonight.sellable,
            })}
          />
        )}
        {figures && <StatCard
          icon={<Wallet className="size-4" />}
          label={t("Revenue")}
          value={`${cur()}${inr0(revenue)}`}
          sub={
            (roomRevenueToday > 0 || revpar > 0
              ? t("RevPAR {amount} · room {room}", {
                  amount: `${cur()}${inr0(revpar)}`,
                  room: `${cur()}${inr0(roomRevenueToday)}`,
                  // keep "room 18,480" together if the line has to wrap
                }).replace(/ (\S+)$/, "\u00a0$1")
              : t("RevPAR {amount} · no room charges posted today", {
                  amount: `${cur()}${inr0(revpar)}`,
                }))
          }
          spark={mkTrend(revenue)}
          to="/dashboard"
        />}
        <StatCard
          icon={<ListChecks className="size-4" />}
          label={t("Open tasks")}
          value={tasksN}
          sub={
            (overdueN
              ? t("{n} overdue · Housekeeping", { n: overdueN })
              : t("Housekeeping"))
          }
          to={"/housekeeping"}
        />
      </div>
      {discrepancyRooms.length > 0 && (
        <div
          role="status"
          className="flex flex-wrap items-center gap-2 rounded-lg border border-warning-line bg-warning-subtle px-3 py-2 text-xs text-warning-ink"
        >
          <span className="font-medium">{t("Room status differs from in-house stays")}</span>
          <span>{discrepancyRooms.join(", ")}</span>
        </div>
      )}
      {kpi && figures && (
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-6">
          {moneyTiles.map((m) => (
            <Link
              key={m.label}
              to={m.to}
              className="rounded-lg border border-line bg-surface px-3 py-2 transition-colors hover:border-accent-line-strong"
            >
              <div className="text-[11px] font-medium text-muted-ink">{m.label}</div>
              <div className={cn("text-sm font-semibold tabular-nums", m.tone ?? "text-ink")}>{m.value}</div>
            </Link>
          ))}
        </div>
      )}
      {kpi?.forecast?.length > 0 && (
        <OccupancyForecast days={kpi.forecast} summary={kpi.forecast_summary} />
      )}
      </div>
    ),
    booking_requests: <BookingRequests refreshKey={refreshKey} onChanged={refresh} />,
    arrivals: (
      <Card>
        <CardHeader>
          <CardTitle>{t("Arrivals")}</CardTitle>
          <Link to="/in-house?tab=arrivals" className="text-xs font-medium text-accent-ink hover:underline">{t("View all")}</Link>
        </CardHeader>
        <CardContent className="pt-1">
          <ReservationList
            rows={snap?.arrivals ?? []}
            empty={t("No arrivals expected today.")}
            action={(row) => (
              <span className="flex items-center gap-1">
                {snap?.business_date && row.check_in_date <= snap.business_date && (
                  <Button
                    variant="ghost"
                    className="text-danger-ink"
                    disabled={busy === row.name}
                    onClick={() => setMarkingNoShow(row.name)}
                  >
                    {t("No-show")}
                  </Button>
                )}
                <Button
                  disabled={busy === row.name}
                  onClick={() => setCheckingIn(row.name)}
                >
                  {t("Check in")}
                </Button>
              </span>
            )}
          />
        </CardContent>
      </Card>
    ),
    departures: (
      <Card>
        <CardHeader>
          <CardTitle>{t("Departures")}</CardTitle>
          <Link to="/in-house?tab=departures" className="text-xs font-medium text-accent-ink hover:underline">{t("View all")}</Link>
        </CardHeader>
        <CardContent className="pt-1">
          <ReservationList
            rows={snap?.departures_due ?? []}
            empty={t("No departures due today.")}
            action={(row) => (
              <Button
                variant="outline"
                disabled={busy === row.name}
                onClick={() => setCheckingOut(row.name)}
              >
                {t("Check out")}
              </Button>
            )}
          />
        </CardContent>
      </Card>
    ),
    room_board: (
      <Card>
        <CardHeader>
          <CardTitle>{t("Room board")}</CardTitle>
          <span className="flex min-w-0 items-center gap-3">
            <span className="hidden truncate text-xs text-muted-ink sm:inline">
              {t("Click a room to change its status or open it")}
            </span>
            <Link
              to="/room-board"
              className="shrink-0 text-sm font-medium text-accent-ink hover:underline"
            >
              {t("Open full view")}
            </Link>
          </span>
        </CardHeader>
        <CardContent>
          <div className="mb-3 flex flex-wrap gap-1 border-b border-line-subtle">
            {["All", ...floors].map((f) => (
              <button
                key={f}
                onClick={() => setFloor(f)}
                className={cn(
                  "relative px-3 py-1.5 text-sm font-medium",
                  floor === f
                    ? "text-accent-ink"
                    : "text-muted-ink hover:text-secondary-ink",
                )}
              >
                {f === "All" ? t("All Floors") : ordinalFloor(f, t, lang)}
                {floor === f && (
                  <span className="absolute inset-x-2 -bottom-px h-0.5 rounded-full bg-accent-fill" />
                )}
              </button>
            ))}
          </div>
          <div className="space-y-3">
            {shownFloors.map((fl) => (
              <div key={fl} className="flex items-start gap-3">
                <div className="w-16 shrink-0 pt-2 text-xs font-medium text-muted-ink">
                  {ordinalFloor(fl, t, lang)}
                </div>
                <div className="grid flex-1 grid-cols-[repeat(auto-fill,minmax(8rem,1fr))] gap-2">
                  {allRooms
                    .filter((r) => floorOf(r) === fl)
                    .map((room) => renderRoom(room))}
                </div>
              </div>
            ))}
          </div>
          <div className="mt-3 flex flex-wrap gap-2 text-xs text-muted-ink">
            <Badge tone="green">{t("Clean")}</Badge>
            <Badge tone="indigo">{t("Pickup")}</Badge>
            <Badge tone="sky">{t("Inspected")}</Badge>
            <Badge tone="amber">{t("Dirty")}</Badge>
            <Badge tone="orange">{t("Out of Service")}</Badge>
            <Badge tone="rose">{t("Out of Order")}</Badge>
            <span className="inline-flex items-center gap-1">
              <BedDouble className="size-3.5" aria-hidden /> {t("occupied")}
            </span>
          </div>
        </CardContent>
      </Card>
    ),
    in_house: (
      <Card>
        <CardHeader>
          <CardTitle>{t("In-house guests")}</CardTitle>
          <Link to="/in-house?tab=in-house" className="text-xs font-medium text-accent-ink hover:underline">
            {t("{n} staying", { n: inhouseN })}
          </Link>
        </CardHeader>
        <CardContent className="pt-1">
          <InHouseTable rows={snap?.in_house ?? []} today={snap?.date} />
        </CardContent>
      </Card>
    ),
    housekeeping: (
      <Card>
        <CardHeader>
          <CardTitle>{t("Housekeeping")}</CardTitle>
          <span className="text-xs text-muted-ink">
            {t("{pct}% occupied · {occupied} of {total} sellable", {
              pct: occupancyPct,
              occupied: occupied ?? 0,
              total: sellableN,
            })}
          </span>
        </CardHeader>
        <CardContent>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            {hkStats.map((s) => (
              <Link
                to="/housekeeping-board"
                key={s.label}
                className="flex items-center gap-2 rounded-lg border border-line px-3 py-2 hover:border-accent-line-strong"
              >
                <span className={cn("size-2 rounded-full", s.dot)} />
                <span className="text-lg font-semibold tabular-nums">
                  {s.value}
                </span>
                <span className="text-xs text-muted-ink">{translate(s.label)}</span>
              </Link>
            ))}
          </div>
        </CardContent>
      </Card>
    ),
    open_tasks: <OpenTasksCard refreshKey={refreshKey} />,
  }
  const activeLayout = layout ?? DEFAULT_TODAY_LAYOUT
  const visible = (ids?: WidgetId[]) => (ids ?? []).filter((id) => !activeLayout.hidden?.includes(id))
  const top = visible(activeLayout.top)
  const left = visible(activeLayout.left)
  const right = visible(activeLayout.right)

  return (
    <div>
      <div className="mb-5 flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-ink">
            {t("Front Desk Overview")}
          </h1>
          <p className="mt-0.5 text-sm text-muted-ink">
            {greeting}. {t("Here's what's happening today.")}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <div className="rounded-lg border border-line bg-surface px-3 py-1.5 text-sm font-medium tabular-nums text-secondary-ink">
            {prettyDate}
          </div>
          <Button
            variant="outline"
            disabled={!layoutInfo}
            onClick={() => setCustomizing(true)}
            title={t("Choose what Today shows")}
          >
            <SlidersHorizontal className="size-4" aria-hidden />
            {t("Customize")}
          </Button>
        </div>
      </div>

      {error && (
        <div className="mb-4 rounded-lg border border-danger-line bg-danger-subtle px-4 py-2 text-sm text-danger-ink">
          {translate(error)}
        </div>
      )}

      {top.map((id) => (
        <div key={id}>{widgets[id]}</div>
      ))}

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-5">
        {left.length > 0 && (
          <div className={cn("min-w-0 space-y-4", right.length ? "lg:col-span-2" : "lg:col-span-5")}>
            {left.map((id) => (
              <div key={id} className="min-w-0">
                {widgets[id]}
              </div>
            ))}
          </div>
        )}
        {right.length > 0 && (
          <div className={cn("min-w-0 space-y-4", left.length ? "lg:col-span-3" : "lg:col-span-5")}>
            {right.map((id) => (
              <div key={id} className="min-w-0">
                {widgets[id]}
              </div>
            ))}
          </div>
        )}
      </div>
      {customizing && layoutInfo && (
        <CustomizeToday
          info={layoutInfo}
          current={layout}
          onClose={() => setCustomizing(false)}
          onSaved={(info) => {
            setLayoutInfo(info)
            setLayout(info.layout)
          }}
        />
      )}
      {checkingOut && (
        <CheckOutDialog
          reservation={checkingOut}
          onClose={() => setCheckingOut(null)}
          onDone={() => {
            setCheckingOut(null)
            setPanelKey((k) => k + 1)
            void refresh()
          }}
          onOpenReservation={(name) => setCheckingOut(name)}
        />
      )}
      {roomPanel && !checkingOut && !checkingIn && !moving && (
        <RoomDrawer
          room={roomPanel.room}
          initialTab={roomPanel.tab}
          reloadKey={panelKey}
          onClose={() => setRoomPanel(null)}
          onChanged={() => void refresh()}
          onCheckOut={setCheckingOut}
          onCheckIn={setCheckingIn}
          onMove={(res, number) => setMoving({ res, number })}
        />
      )}
      {moving && (
        <RoomChangeDialog
          reservation={moving.res}
          currentRoomNumber={moving.number}
          onClose={() => setMoving(null)}
          onMoved={() => {
            setMoving(null)
            setPanelKey((k) => k + 1)
            void refresh()
          }}
        />
      )}
      {checkingIn && (
        <CheckInDialog
          reservation={checkingIn}
          onClose={() => setCheckingIn(null)}
          onDone={() => {
            setCheckingIn(null)
            setPanelKey((k) => k + 1)
            refresh()
          }}
        />
      )}
      {markingNoShow && (
        <NoShowDialog
          reservation={markingNoShow}
          onClose={() => setMarkingNoShow(null)}
          onDone={() => {
            setMarkingNoShow(null)
            setPanelKey((k) => k + 1)
            refresh()
          }}
        />
      )}
    </div>
  )
}
