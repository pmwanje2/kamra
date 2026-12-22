import { lazy, Suspense, useEffect, useRef, useState } from "react"
import {
  ChevronDown,
  Globe,
  KeyRound,
  LayoutGrid,
  LogOut,
  Menu,
  Moon,
  Plus,
  Search,
  Settings as SettingsIcon,
  Sun,
  UserRound,
  X,
} from "lucide-react"
import { NavLink, Outlet, useLocation, useNavigate } from "react-router-dom"
import UpdateNag from "./components/UpdateNag"
import ErrorBoundary from "./components/ErrorBoundary"
import SetupNag from "./components/SetupNag"
import { Avatar } from "./components/ui/avatar"
import { Button } from "./components/ui/button"
import {
  appForPath,
  useConnectedApps,
  visibleApps,
  type AppDef,
  type AppNavItem,
} from "./lib/apps"
import ConnectedAppIcon from "./components/ConnectedAppIcon"
import {
  call,
  enabledModules,
  getCurrentProperty,
  myProperties,
  setCurrentProperty,
  type PropertyRow,
} from "./lib/api"
import BrandMark from "./components/BrandMark"
import { assistantDisabled, brandTitle, product, SERVICE_ROLE, upstreamHome, whiteLabel } from "./lib/brand"
import { useAuth } from "./lib/auth"
import { subscribeRealtime } from "./lib/realtime"
import { getTheme, setTheme } from "./lib/theme"
import { setLang } from "./lib/dir"
import { useOfferedLanguages, useT } from "./lib/i18n"
import { loadLocale, useLocale } from "./lib/money"
import { cn, formatDate } from "./lib/utils"
import { useKiosk } from "./lib/kiosk"
import { getSiteInfo, versionLabel } from "./lib/siteInfo"
import AlertSettings from "./components/AlertSettings"
import NotificationHost from "./components/NotificationHost"
import NotificationBell from "./components/NotificationBell"
import { MyApprovalPinModal } from "./components/MyApprovalPinModal"


// On-demand UI kept out of the entry chunk: the booking dialog opens on
// request; the palette and help panel load right after the shell paints.
import { preferFull, type FixedRate } from "./lib/quickReservation"
const QuickReservationDialog = lazy(() => import("./components/QuickReservationDialog"))
const BookingDialog = lazy(() =>
  import("./components/BookingDialog").then((m) => ({ default: m.BookingDialog })),
)
const CommandPalette = lazy(() =>
  import("./components/CommandPalette").then((m) => ({ default: m.CommandPalette })),
)
const HelpPanel = lazy(() => import("./components/HelpPanel"))

export interface BookingInitial {
  mode?: "full" | "quick"
  salutation?: string
  rate_plan?: string
  meal_plan?: string
  fixed_rate?: FixedRate
  room_type?: string
  /** a specific room (a vacant tape chart cell); used while room_type matches */
  room?: string
  room_number?: string
  date?: string
  guest?: string
  guest_name?: string
  phone?: string
  /** nights to book (default one) */
  nights?: number
  /** the picked guest's past stays (their profile card), never nights */
  stays?: number
  adults?: number
  children?: number
  walkIn?: boolean
  hold_expires_on?: string
}

export interface ShellContext {
  property?: string
  refreshKey: number
  canBook: boolean
  openBooking: (initial: BookingInitial) => void
  /** The property's enabled_modules (empty = all; undefined while loading) -
   *  the same filter the sidebar and MCP apply. */
  modules?: string[]
}

// mirrors @require_roles on kamra.api.create_booking / walk_in (admins always pass)
const BOOKING_ROLES = [
  "Front Desk",
  SERVICE_ROLE,
  "Hotel Admin",
  "System Manager",
  "Administrator",
]

function SearchShortcut() {
  const { t } = useT()
  const isMac = /Mac|iP(hone|ad|od)/.test(navigator.platform)
  const combo = isMac ? "⌘K" : "Ctrl+K"
  return (
    <button
      onClick={() => window.dispatchEvent(new Event("kamra:open-palette"))}
      title={t("Search: find a guest or booking, or jump anywhere - press {combo}", { combo: isMac ? "⌘ Command" : "Ctrl" + " + K" })}
      aria-label={t("Open search")}
      className="flex w-full min-w-0 items-center gap-2 overflow-hidden rounded-lg border border-line bg-canvas/70 px-3 py-2 text-sm text-muted-ink hover:bg-subtle hover:text-secondary-ink"
    >
      <Search className="size-4 shrink-0" aria-hidden />
      <span className="min-w-0 truncate whitespace-nowrap">{t("Search guests, bookings, screens, settings…")}</span>
      <kbd className="ms-auto hidden shrink-0 rounded border border-line bg-surface px-1.5 py-0.5 text-[10px] font-semibold text-muted-ink md:inline">
        {combo}
      </kbd>
    </button>
  )
}

/** Account menu: theme, profile, settings, sign out — keeps the top bar quiet. */
function AccountMenu({
  user,
  canManageApprovalPin,
  onSignOut,
}: {
  user: string
  canManageApprovalPin: boolean
  onSignOut: () => void
}) {
  const { t } = useT()
  const navigate = useNavigate()
  const [pinOpen, setPinOpen] = useState(false)
  const [open, setOpen] = useState(false)
  const [dark, setDark] = useState(() =>
    document.documentElement.classList.contains("dark"),
  )
  const ref = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false)
    }
    window.addEventListener("mousedown", onDown)
    window.addEventListener("keydown", onKey)
    return () => {
      window.removeEventListener("mousedown", onDown)
      window.removeEventListener("keydown", onKey)
    }
  }, [open])

  const go = (to: string) => {
    setOpen(false)
    navigate(to)
  }

  const itemCls =
    "flex w-full items-center gap-2.5 rounded-md px-2.5 py-2 text-sm text-secondary-ink hover:bg-canvas"

  return (
    <div className="relative" ref={ref}>
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-label={t("Account menu")}
        aria-expanded={open}
        aria-haspopup="menu"
        title={user}
        className="inline-flex max-w-[11rem] items-center gap-1.5 rounded-lg px-1.5 py-1 text-secondary-ink hover:bg-subtle hover:text-ink"
      >
        <Avatar name={user} className="size-7 text-[10px]" />
        <span className="hidden min-w-0 truncate text-xs font-medium sm:inline">
          {user}
        </span>
        <ChevronDown className="size-3.5 shrink-0 text-muted-ink" aria-hidden />
      </button>
      {open && (
        <div
          role="menu"
          className="absolute end-0 top-10 z-50 w-56 rounded-lg border border-line bg-surface p-1.5 shadow-lg ring-1 ring-black/5"
        >
          <p className="truncate px-2.5 py-1.5 text-xs font-medium text-muted-ink">
            {user}
          </p>
          <div className="my-1 border-t border-line-subtle" />
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => {
              setTheme(dark ? "light" : "dark")
              setDark(!dark)
            }}
          >
            {dark ? (
              <Sun className="size-4 shrink-0 text-muted-ink" aria-hidden />
            ) : (
              <Moon className="size-4 shrink-0 text-muted-ink" aria-hidden />
            )}
            <span className="min-w-0 flex-1 text-start">
              {dark ? t("Switch to light mode") : t("Switch to dark mode")}
            </span>
            {getTheme() === "system" ? (
              <span className="text-[10px] text-muted-ink">{t("System")}</span>
            ) : null}
          </button>
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => go("/settings/appearance")}
          >
            <UserRound className="size-4 shrink-0 text-muted-ink" aria-hidden />
            {t("Profile")}
          </button>
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => go("/settings/general")}
          >
            <SettingsIcon className="size-4 shrink-0 text-muted-ink" aria-hidden />
            {t("Settings")}
          </button>
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => go("/update-password")}
          >
            <KeyRound className="size-4 shrink-0 text-muted-ink" aria-hidden />
            {t("Change password")}
          </button>
          {canManageApprovalPin && (
            <button type="button" role="menuitem" className={cn(itemCls, "min-h-11")} onClick={() => {
              setOpen(false)
              setPinOpen(true)
            }}>
              <KeyRound className="size-4 shrink-0 text-muted-ink" aria-hidden />
              {t("My Approval PIN")}
            </button>
          )}
          <div className="my-1 border-t border-line-subtle" />
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => {
              setOpen(false)
              onSignOut()
            }}
          >
            <LogOut className="size-4 shrink-0 text-muted-ink" aria-hidden />
            {t("Sign out")}
          </button>
        </div>
      )}
      {pinOpen && <MyApprovalPinModal onClose={() => setPinOpen(false)} />}
    </div>
  )
}

/** Language beside the account menu: switches every screen at once. */
function LanguageToggle() {
  const { t, lang } = useT()
  const langs = useOfferedLanguages()
  return (
    <label
      title={t("Language")}
      className="flex items-center gap-1 rounded-lg p-1.5 text-muted-ink hover:bg-subtle hover:text-secondary-ink"
    >
      <Globe className="size-4 shrink-0" aria-hidden />
      <select
        aria-label={t("Language")}
        value={lang}
        onChange={(e) => setLang(e.target.value)}
        className="max-w-[6rem] cursor-pointer bg-transparent text-xs outline-none"
      >
        {langs.map((l) => (
          <option key={l.code} value={l.code}>
            {l.nativeLabel}
          </option>
        ))}
      </select>
    </label>
  )
}

/** App switcher in the top bar: quiet grid, one accent for the current app. */
function AppSwitcher({ apps, current }: { apps: AppDef[]; current: AppDef }) {
  const { t } = useT()
  const [open, setOpen] = useState(false)
  const navigate = useNavigate()
  const ref = useRef<HTMLDivElement>(null)
  const connected = useConnectedApps()

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    window.addEventListener("mousedown", onDown)
    return () => window.removeEventListener("mousedown", onDown)
  }, [open])

  const go = (app: AppDef) => {
    setOpen(false)
    const first = app.items.find((i) => i.to)
    if (first?.to) navigate(first.to, { state: { app: app.id } })
    else if (app.items[0]?.href) window.open(app.items[0].href, "_blank", "noreferrer")
  }

  return (
    <div className="relative" ref={ref}>
      <button
        onClick={() => setOpen((o) => !o)}
        aria-label={t("Switch app")}
        title={t("Switch app")}
        className="flex size-8 items-center justify-center rounded-md text-muted-ink hover:bg-subtle hover:text-ink"
      >
        <LayoutGrid className="size-4" strokeWidth={1.75} aria-hidden />
      </button>
      {open && (
        <div className="absolute start-0 top-10 z-50 w-64 rounded-lg border border-line bg-surface p-1.5 shadow-lg ring-1 ring-black/5">
          <div className="grid grid-cols-3 gap-0.5">
            {apps.map((app) => {
              const active = app.id === current.id
              return (
                <button
                  key={app.id}
                  onClick={() => go(app)}
                  className={cn(
                    "flex flex-col items-center gap-1.5 rounded-md px-1.5 py-2.5 text-center transition-colors",
                    active ? "bg-subtle" : "hover:bg-canvas",
                  )}
                >
                  <span
                    className={cn(
                      "flex size-9 items-center justify-center rounded-md border",
                      active
                        ? "border-accent-line bg-accent-subtle text-accent-ink"
                        : "border-line bg-surface text-secondary-ink",
                    )}
                  >
                    <app.icon className="size-4" strokeWidth={1.75} aria-hidden />
                  </span>
                  <span
                    className={cn(
                      "text-[11px] font-medium leading-tight",
                      active ? "text-ink" : "text-secondary-ink",
                    )}
                  >
                    {t(app.name)}
                  </span>
                </button>
              )
            })}
          </div>
          {connected.length > 0 && (
            <div className="mt-1 grid grid-cols-3 gap-0.5 border-t border-line-subtle pt-1">
              {connected.map((app) => (
                <a
                  key={app.app_id}
                  href={app.url}
                  target="_blank"
                  rel="noreferrer"
                  onClick={() => setOpen(false)}
                  className="flex flex-col items-center gap-1.5 rounded-md px-1.5 py-2.5 text-center transition-colors hover:bg-canvas"
                >
                  <span className="flex size-9 items-center justify-center rounded-md border border-line bg-surface text-secondary-ink">
                    <ConnectedAppIcon src={app.icon} />
                  </span>
                  <span className="text-[11px] font-medium leading-tight text-secondary-ink">
                    {app.name}
                  </span>
                </a>
              ))}
            </div>
          )}
          <NavLink
            to="/apps"
            onClick={() => setOpen(false)}
            className="mt-1 block rounded-md px-3 py-2 text-center text-xs font-medium text-muted-ink hover:bg-canvas hover:text-ink"
          >
            {t("View all apps")}
          </NavLink>
        </div>
      )}
    </div>
  )
}

export default function AppShell() {
  const { user, canManageApprovalPin, roles, signOut } = useAuth()
  const { t } = useT()
  const location = useLocation()
  const navigate = useNavigate()
  const [booking, setBooking] = useState<BookingInitial | null>(null)
  const [refreshKey, setRefreshKey] = useState(0)
  const [properties, setProperties] = useState<PropertyRow[]>([])
  const [property, setProperty] = useState(getCurrentProperty())
  const [demoMode, setDemoMode] = useState(false)
  const [build, setBuild] = useState<string | null>(null)
  // co-branding: the hotel's name and logo on top, product brand kept beneath
  const [brand, setBrand] = useState<{ name: string | null; logo: string | null }>({ name: null, logo: null })
  const [navOpen, setNavOpen] = useState(false)

  useEffect(() => {
    getSiteInfo().then((info) => {
      setBuild(versionLabel(info))
      setBrand({ name: info.brand_name ?? null, logo: info.brand_logo ?? null })
      document.title = !whiteLabel() && info.brand_name ? `${info.brand_name} · ${brandTitle()}` : brandTitle()
    })
  }, [])

  // Phone drawer: close when the route changes (tap a nav link).
  useEffect(() => {
    setNavOpen(false)
  }, [location.pathname])

  useEffect(() => {
    if (!navOpen) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setNavOpen(false)
    }
    document.addEventListener("keydown", onKey)
    document.body.style.overflow = "hidden"
    return () => {
      document.removeEventListener("keydown", onKey)
      document.body.style.overflow = ""
    }
  }, [navOpen])

  const activeProperty = properties.find(p => p.name === property)
  const [businessRevision, setBusinessRevision] = useState(0)
  useEffect(() => {
    const changed = () => setBusinessRevision(n => n + 1)
    window.addEventListener("kamra:business-date", changed)
    window.addEventListener("focus", changed)
    const timer = window.setInterval(changed, 60000)
    return () => { window.clearInterval(timer); window.removeEventListener("focus", changed); window.removeEventListener("kamra:business-date", changed) }
  }, [])
  useEffect(() => {
    let live = true
    myProperties().then((props) => {
      if (!live) return
      setProperties(props)
      if (props.length === 0) {
        setCurrentProperty("")
        setProperty("")
        // Fresh install: force setup wizard when no property exists yet.
        if (
          !whiteLabel() && location.pathname !== "/setup" &&
          !location.pathname.startsWith("/setup/")
        ) {
          navigate("/setup", { replace: true })
        }
        return
      }
      const selected = props.find(p => p.name === getCurrentProperty()) ?? props[0]
      setCurrentProperty(selected.name, { confirmed: true })
      setProperty(selected.name)
    })
    return () => { live = false }
  }, [location.pathname, navigate, property, businessRevision])

  useEffect(() => {
    call<{ demo_mode: boolean }>("kamra.public_api.site_info")
      .then((info) => setDemoMode(info.demo_mode))
      .catch(() => setDemoMode(false))
  }, [location.pathname, navigate])

  useEffect(() => subscribeRealtime(() => setRefreshKey((k) => k + 1)), [])

  // subscribe to locale/date_format updates so header Business date re-formats live
  useLocale()
  // currency symbol + number locale follow the property's country pack
  useEffect(() => {
    if (!activeProperty?.name || activeProperty.name !== getCurrentProperty()) return
    setCurrentProperty(activeProperty.name, { confirmed: true })
    loadLocale().then(() => setRefreshKey((k) => k + 1))
  }, [activeProperty?.name])

  function switchProperty(name: string) {
    setCurrentProperty(name)
    setProperty(name)
  }
  // a screen can switch the property too (the owner view on a phone)
  useEffect(() => {
    const on = (e: Event) => setProperty((e as CustomEvent<string>).detail)
    window.addEventListener("kamra:property", on)
    return () => window.removeEventListener("kamra:property", on)
  }, [])

  // which parts of the product this property runs - undefined until it
  // answers, so nothing flashes in and then disappears
  const [modules, setModules] = useState<string[] | undefined>(undefined)
  useEffect(() => {
    let live = true
    setModules(undefined)
    if (!activeProperty?.name) return
    const load = () =>
      enabledModules()
        .then(result => { if (live) setModules(result) })
        .catch(() => { if (live) setModules(undefined) })
    load()
    // Settings → Modules switches one on or off without a reload
    window.addEventListener("kamra:modules-changed", load)
    return () => {
      live = false
      window.removeEventListener("kamra:modules-changed", load)
    }
  }, [activeProperty?.name])

  const apps = visibleApps(roles, modules)
  // the app the desk was last in, kept across reloads of a shared page
  const lastApp = useRef<string | undefined>(
    (() => {
      try {
        return sessionStorage.getItem("kamra:app") ?? undefined
      } catch {
        return undefined
      }
    })(),
  )
  // the switcher / launcher / palette name the app they open (state.app)
  const routeApp = appForPath(
    location.pathname, apps,
    location.pathname === "/settings/fnb" ? undefined :
      (location.state as { app?: string } | null)?.app ?? lastApp.current,
  )
  const currentApp = apps.some((a) => a.id === routeApp.id) ? routeApp : apps[0]
  useEffect(() => {
    if (!currentApp) return
    lastApp.current = currentApp.id
    try {
      sessionStorage.setItem("kamra:app", currentApp.id)
    } catch {
      /* private window: the app still follows the page */
    }
  }, [currentApp])
  const floor = location.pathname === "/pos" || location.pathname === "/kitchen"
  const { on: kiosk } = useKiosk()
  const canBook = BOOKING_ROLES.some((r) => roles.includes(r))

  function showBooking(initial: BookingInitial) {
    setBooking({ ...initial, mode: initial.mode === "full" || preferFull(user || "") ? "full" : "quick" })
  }

  // OPERA hotkey (Alt+N) and screen shortcuts dispatch kamra:open-booking to
  // open the single canonical BookingDialog owned by AppShell.
  useEffect(() => {
    const onOpenBooking = (e: Event) => {
      if (!canBook) return
      e.preventDefault()
      const detail = (e as CustomEvent<BookingInitial | undefined>).detail
      showBooking(detail && typeof detail === "object" ? detail : {})
    }
    window.addEventListener("kamra:open-booking", onOpenBooking)
    return () => window.removeEventListener("kamra:open-booking", onOpenBooking)
  }, [canBook, user])

  const items = (currentApp?.items ?? []).filter(
    (item) => !item.roles || item.roles.some((r) => roles.includes(r)),
  )

  const renderItem = (item: AppNavItem) =>
    item.href ? (
      <a
        key={item.href}
        href={item.href}
        target="_blank"
        rel="noreferrer"
        className="flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-sm font-medium text-secondary-ink hover:bg-subtle"
      >
        <item.icon className="size-4 shrink-0" aria-hidden />
        <span className="truncate" title={t(item.label)}>{t(item.label)}</span>
      </a>
    ) : item.featured ? (
      <NavLink
        key={item.to}
        to={item.to!}
        className={({ isActive }) =>
          cn(
            "my-1 flex items-center gap-2.5 rounded-lg border px-2 py-1.5 text-sm font-semibold transition-colors",
            isActive
              ? "border-accent-control bg-accent-fill text-on-solid shadow-sm"
              : "border-accent-line bg-gradient-to-r from-accent-subtle to-surface text-accent-ink hover:border-accent-line hover:from-accent-muted",
          )
        }
      >
        {({ isActive }) => (
          <>
            <span className={cn(
              "flex size-6 shrink-0 items-center justify-center rounded-md",
              isActive ? "bg-on-solid/20 text-on-solid" : "bg-accent-fill text-on-solid",
            )}>
              <item.icon className="size-3.5" aria-hidden />
            </span>
            <span className="truncate" title={t(item.label)}>{t(item.label)}</span>
            <span className={cn(
              "ms-auto rounded-full px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide",
              isActive ? "bg-on-solid/20 text-on-solid" : "bg-accent-muted text-accent-ink",
            )}>{t("AI")}</span>
          </>
        )}
      </NavLink>
    ) : (
      <NavLink
        key={item.to}
        to={item.to!}
        end={item.to === "/"}
        className={({ isActive }) =>
          cn(
            "flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-sm font-medium",
            isActive
              ? "bg-accent-subtle text-accent-ink"
              : "text-secondary-ink hover:bg-subtle",
          )
        }
      >
        <item.icon className="size-4 shrink-0" aria-hidden />
        <span className="truncate" title={t(item.label)}>{t(item.label)}</span>
      </NavLink>
    )

  const navGroups = (() => {
    const groups: { label?: string; items: typeof items }[] = []
    for (const item of items) {
      const g = item.group
      const last = groups[groups.length - 1]
      if (!last || last.label !== g) {
        groups.push({ label: g, items: [item] })
      } else {
        last.items.push(item)
      }
    }
    return groups.map((g, gi) => (
      <div key={g.label ?? `ungrouped-${gi}`} className={gi > 0 ? "mt-3" : undefined}>
        {g.label ? (
          <div className="mb-1 px-2.5 text-[10px] font-semibold uppercase tracking-[0.14em] text-muted-ink">
            {t(g.label)}
          </div>
        ) : null}
        <div className="space-y-0.5">{g.items.map(renderItem)}</div>
      </div>
    ))
  })()

  const navBrand = (
    <NavLink
      to="/"
      end
      aria-label={t("Home")}
      className="flex items-center gap-2 rounded-lg px-1 outline-none focus-visible:ring-2 focus-visible:ring-accent-control"
    >
      <BrandMark legacyLogo={whiteLabel() ? undefined : brand.logo} className="size-7" decorative />
      {!whiteLabel() && brand.name ? (
        <span className="min-w-0 leading-tight">
          <span className="block truncate text-sm font-semibold text-ink">{brand.name}</span>
          <span className="block text-[10px] font-semibold uppercase tracking-[0.2em] text-accent-text">{brandTitle()}</span>
        </span>
      ) : (
        <span className="text-lg font-semibold tracking-tight text-ink">
          {product()}
          {!whiteLabel() && <span className="ms-1 align-middle text-[10px] font-semibold tracking-[0.2em] text-accent-text">
            PMS
          </span>}
        </span>
      )}
    </NavLink>
  )

  const navAppLabel = currentApp ? (
    <div className="mb-2 flex items-center gap-2 rounded-lg px-2 py-1.5">
      <span
        className={cn(
          "flex size-6 items-center justify-center rounded-md",
          currentApp.tint,
        )}
      >
        <currentApp.icon className="size-3.5" aria-hidden />
      </span>
      <span className="text-sm font-semibold text-ink">
        {t(currentApp.name)}
      </span>
    </div>
  ) : null

  const navFooter = (
    <>
      <div className="mt-auto pt-6">
        <AlertSettings />
      </div>
      {!whiteLabel() && build ? (
        <p
          className="px-2.5 pt-2 text-[11px] text-muted-ink"
          title={t("The {product} version this site is running")}
        >
          {product()} v{build}
        </p>
      ) : null}
    </>
  )

  return (
    // Floor pages (POS / Kitchen) get a bounded frame at lg+ so only pane
    // content scrolls; everything else keeps normal page flow.
    <div className={cn("flex min-h-screen flex-col", floor && "lg:h-screen")}>
      <NotificationHost />
      {!whiteLabel() && demoMode && !kiosk && (
        <div className="bg-warning-fill px-4 py-1.5 text-center text-xs font-medium text-on-solid">
          {t("Shared playground, not your hotel. Data is wiped every night.")}
          {" "}
          <a
            href={upstreamHome()}
            className="underline underline-offset-2 hover:opacity-90"
          >
            {t("Get your own {product} →")}
          </a>
        </div>
      )}
      {!whiteLabel() && !kiosk && !demoMode && <UpdateNag />}
      {!whiteLabel() && !kiosk && !demoMode && activeProperty && <SetupNag key={activeProperty.name} property={activeProperty.name} />}
      <div className="flex min-h-0 flex-1">
      {!kiosk && (
      <aside className="hidden print:hidden w-56 shrink-0 flex-col border-e border-line bg-surface px-3 py-5 sm:sticky sm:top-0 sm:flex sm:h-screen sm:overflow-y-auto sm:overscroll-contain">
        <div className="mb-5">{navBrand}</div>
        {navAppLabel}
        <nav className="space-y-0.5">{navGroups}</nav>
        {navFooter}
      </aside>
      )}

      {/* Phone: same nav as the sticky aside, in a start-edge drawer (aside is sm+ only). */}
      {!kiosk && navOpen && (
        <div className="fixed inset-0 z-50 sm:hidden print:hidden" role="dialog" aria-modal="true" aria-label={t("Navigation")}>
          <div
            className="absolute inset-0 bg-black/40 animate-fade-in"
            onClick={() => setNavOpen(false)}
            aria-hidden
          />
          <aside className="absolute inset-y-0 start-0 flex w-64 max-w-[85vw] flex-col border-e border-line bg-surface px-3 py-5 shadow-2xl animate-fade-in">
            <div className="mb-5 flex items-center justify-between gap-2">
              <div className="min-w-0 flex-1">{navBrand}</div>
              <button
                type="button"
                className="grid size-9 shrink-0 place-items-center rounded-lg text-muted-ink hover:bg-subtle"
                aria-label={t("Close")}
                onClick={() => setNavOpen(false)}
              >
                <X className="size-5" aria-hidden />
              </button>
            </div>
            {navAppLabel}
            <nav className="min-h-0 flex-1 space-y-0.5 overflow-y-auto">{navGroups}</nav>
            {navFooter}
          </aside>
        </div>
      )}

      <div className="flex min-w-0 flex-1 flex-col">
        {!kiosk && (
        <header className="sticky top-0 z-40 print:hidden flex min-w-0 items-center flex-wrap gap-1 border-b border-line bg-surface/90 px-2 sm:gap-2 sm:px-4 py-2.5 backdrop-blur">
          <button
            type="button"
            className="grid size-8 shrink-0 place-items-center rounded-md text-muted-ink hover:bg-subtle hover:text-ink sm:hidden"
            aria-label={t("Open menu")}
            title={t("Open menu")}
            aria-expanded={navOpen}
            onClick={() => setNavOpen(true)}
          >
            <Menu className="size-5" strokeWidth={1.75} aria-hidden />
          </button>
          <AppSwitcher apps={apps} current={currentApp ?? apps[0]} />
          {properties.length > 1 ? (
            <select
              className="min-w-0 max-w-[40vw] truncate rounded-lg border border-line bg-surface px-2.5 py-1.5 text-sm font-medium focus:outline-2 focus:outline-focus lg:max-w-xs"
              value={property}
              onChange={(e) => switchProperty(e.target.value)}
              aria-label={t("Property")}
            >
              {properties.map((p) => (
                <option key={p.name} value={p.name}>
                  {p.property_name}
                  {p.city ? ` · ${p.city}` : ""}
                </option>
              ))}
            </select>
          ) : (
            <span className="min-w-0 truncate text-sm font-medium text-secondary-ink">
              {properties[0]?.property_name ?? ""}
            </span>
          )}
          {activeProperty && <div className="order-last flex w-full flex-wrap items-center gap-2 text-xs sm:order-none sm:w-auto" aria-live="polite">
            <span className="inline-flex items-center gap-1 whitespace-nowrap rounded bg-subtle px-2 py-1"><span>{t("Business date")}</span><span aria-hidden>·</span><bdi>{formatDate(activeProperty.business_date)}</bdi></span>
            {activeProperty.business_date !== activeProperty.calendar_date && <span className="rounded bg-warning-subtle px-2 py-1 text-warning-ink">{t("Calendar {date} · End of Day pending", {date: formatDate(activeProperty.calendar_date)})}</span>}
          </div>}
          <div className="flex min-w-0 flex-1 justify-center sm:px-2">
            <div className="hidden w-full max-w-md 2xl:block">
              <SearchShortcut />
            </div>
            <button
              type="button"
              onClick={() => window.dispatchEvent(new Event("kamra:open-palette"))}
              aria-label={t("Open search")}
              title={t("Open search")}
              className="ms-auto grid size-9 place-items-center rounded-lg text-muted-ink hover:bg-subtle 2xl:hidden"
            >
              <Search className="size-4" aria-hidden />
            </button>
          </div>
          <div className="flex shrink-0 items-center gap-2 sm:gap-3">
            {activeProperty && <NotificationBell key={activeProperty.name} property={activeProperty.name} />}
            <LanguageToggle />
            {user ? <AccountMenu user={user} canManageApprovalPin={canManageApprovalPin} onSignOut={signOut} /> : null}
            {canBook && (
              <Button onClick={() => showBooking({})} aria-label={t("New booking")}>
                <Plus className="size-4" aria-hidden />
                <span className="hidden sm:inline">{t("New booking")}</span>
              </Button>
            )}
          </div>
        </header>
        )}

        <main
          key={property}
          className={
            floor
              ? cn(
                  "max-w-none",
                  kiosk
                    ? "h-[100dvh] overflow-hidden p-0"
                    : "min-h-[calc(100dvh-3.5rem)] overflow-auto p-3 lg:min-h-0 lg:flex-1 lg:overflow-hidden",
                )
              : "w-full max-w-none px-4 py-6 lg:px-6"
          }
        >
          <ErrorBoundary>
          <Outlet
            context={
              {
                property: activeProperty?.name,
                refreshKey,
                canBook,
                modules,
                openBooking: (initial) => {
                  if (canBook) showBooking(initial)
                },
              } satisfies ShellContext
            }
          />
          </ErrorBoundary>
        </main>
      </div>

      {/* Never float over the till / kitchen pass in focus mode. */}
      {!kiosk && (
        <Suspense fallback={null}>
          {activeProperty && !assistantDisabled() && <HelpPanel key={activeProperty.name} />}
          <CommandPalette />
        </Suspense>
      )}

      {booking && canBook && (
        <Suspense fallback={null}>
          {booking.mode === "full" ? <BookingDialog
            initial={booking}
            onClose={() => setBooking(null)}
            onBooked={() => setRefreshKey((k) => k + 1)}
          /> : <QuickReservationDialog initial={booking} viewer={user || ""} onClose={() => setBooking(null)}
            onBooked={() => setRefreshKey(k => k + 1)}/>}
        </Suspense>
      )}
    </div>
    </div>
  )
}
