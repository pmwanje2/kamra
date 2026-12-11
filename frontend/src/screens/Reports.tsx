import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Link } from "react-router-dom"
import { BasisBadge, DepartmentTable, KpiCard, OutletSalesTable, ReconciliationDrawer, RevenueBasisBadge, RevenueBridge, TrendTable, type TrendDay } from "../components/analytics"
import type { OutletSalesRow, PeriodPayload } from "../types/analytics"
import AppLink from "../components/AppLink"
import { Mail, Plus, Printer, Trash2 } from "lucide-react"
import { call, getCurrentProperty } from "../lib/api"
import { Button } from "../components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card"
import { formatDate } from "../lib/utils"
import { cur, fmtAmount, roundMoney } from "../lib/money"
import { useT, serverLang, t as translate } from "../lib/i18n"
import { useAuth } from "../lib/auth"
import { SERVICE_ROLE } from "../lib/brand"
import { PrintOrientationControl } from "../components/PrintOrientationControl"
import { measureWidth, printWithOrientation, type PrintWidth } from "../lib/print"

const VOID_REPORT_ROLES = ["Finance", "Hotel Admin", "System Manager", "Administrator"]
const EDIT_ROLES = ["Finance", "Hotel Admin", "System Manager", "Administrator"]
// kamra.reports.manager_flash: the hotel's figures, not the front desk's
const FLASH_ROLES = ["Finance", "Revenue Manager", "Night Auditor", SERVICE_ROLE, "Hotel Admin",
  "System Manager", "Administrator"]

type Tab = "saved" | "builder" | "packs" | "flash"

interface DatasetCol {
  id: string
  label: string
  type: string
}

interface Dataset {
  id: string
  label: string
  description: string
  needs_range: boolean
  columns: DatasetCol[]
  filter_ops: string[]
}

interface SavedReport {
  name: string
  title: string
  dataset: string
  dataset_label: string
  is_shared: boolean
  owner: string
  can_edit: boolean
  schedule_frequency: string
  schedule_time: string
  recipients: string
  last_sent_on: string | null
  modified: string
}

interface Pack {
  id: string
  label: string
  description: string
  sections: string[]
}

interface FilterRow {
  field: string
  op: string
  value: string
}

interface RunPayload {
  title: string
  dataset: string
  from_date: string
  to_date: string
  columns: DatasetCol[]
  rows: Record<string, unknown>[]
  row_count: number
  truncated?: boolean
  totals?: Record<string, number>
  totals_label?: string
  notice?: { message: string; link_label?: string; link_url?: string }
}

interface Day {
  date: string
  rooms_sold: number
  rooms_occupied: number
  available_rooms: number
  occupancy_basis: "in_house" | "posted"
  pax: number
  occupancy_pct: number
  room_revenue: number
  fnb_revenue: number
  other_revenue: number
  allowances: number
  total_revenue: number
  adr: number
  revpar: number
  outlet_warning?: { message: string } | null
  trevpar?: number
  revpax: number
  /** before the night audit, from the rooms in house (in-house basis only) */
  projected_room_revenue?: number
  projected_adr?: number
  projected_revpar?: number
}

interface Flash {
  outlet_warning?: {message: string} | null
  report_date: string
  business_date: string
  basis: "projected" | "actual"
  date: string
  from_date: string
  total_rooms: number
  today: Day | null
  mtd: Day & { occupancy_pct: number }
  movement: { arrivals: number; departures: number; in_house: number; no_shows: number }
  collections: { modes: { mode: string; txns: number; total: number }[]; grand_total: number }
  periods?: { today?: PeriodPayload; mtd?: PeriodPayload; ytd?: PeriodPayload }
  trend: (Day | TrendDay | PeriodPayload)[]
  outlook: { date: string; booked: number; occupancy_pct: number }[]
}

const inr = (n: number) => fmtAmount(n)

function todayISO() {
  return new Date().toISOString().slice(0, 10)
}

function daysAgo(n: number) {
  const d = new Date()
  d.setDate(d.getDate() - n)
  return d.toISOString().slice(0, 10)
}

function downloadText(filename: string, content: string, mime: string) {
  const blob = new Blob([content], { type: mime })
  const url = URL.createObjectURL(blob)
  const a = document.createElement("a")
  a.href = url
  a.download = filename
  a.click()
  URL.revokeObjectURL(url)
}

function Stat(props: { label: string; value: string; sub?: string }) {
  const [open, setOpen] = useState(false)
  return <>
    <button type="button" aria-haspopup="dialog" className="rounded-xl border border-line bg-surface px-4 py-3 text-start" onClick={() => setOpen(true)}>
      <span className="block text-end text-xl font-semibold tabular-nums">{props.value}</span>
      <span className="block text-xs text-muted-ink">{props.label}</span>
      {props.sub && <small>{props.sub}</small>}
    </button>
    {open && <ReconciliationDrawer title={props.label} value={props.value} steps={props.sub ? [props.sub] : []}
      items={[{ label: props.label, value: props.value }]} onClose={() => setOpen(false)} />}
  </>
}

export default function Reports({ initialTab = "saved" }: { initialTab?: Tab }) {
  const { t, lang: language } = useT()
  const { roles } = useAuth()
  const canSeeVoids = roles.some((r) => VOID_REPORT_ROLES.includes(r))
  const canShare = roles.some((r) => EDIT_ROLES.includes(r))

  const [tab, setTab] = useState<Tab>(initialTab)
  const [datasets, setDatasets] = useState<Dataset[]>([])
  const [saved, setSaved] = useState<SavedReport[]>([])
  const [packs, setPacks] = useState<Pack[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const [fromDate, setFromDate] = useState(() => daysAgo(6))
  const [toDate, setToDate] = useState(todayISO)
  const [editName, setEditName] = useState<string | null>(null)
  const [title, setTitle] = useState("")
  const [datasetId, setDatasetId] = useState("")
  const [selectedCols, setSelectedCols] = useState<string[]>([])
  const [filters, setFilters] = useState<FilterRow[]>([])
  const [isShared, setIsShared] = useState(false)
  const [scheduleFrequency, setScheduleFrequency] = useState("Off")
  const [scheduleTime, setScheduleTime] = useState("07:00")
  const [scheduleWeekday, setScheduleWeekday] = useState("Mon")
  const [recipients, setRecipients] = useState("")
  const [groupBy, setGroupBy] = useState("")
  const [preview, setPreview] = useState<RunPayload | null>(null)
  // the grouped preview we drilled down from; null when not drilled in
  const [summary, setSummary] = useState<RunPayload | null>(null)
  const [busy, setBusy] = useState(false)

  // Manager flash
  const [flashDate, setFlashDate] = useState("")
  const [flashFrom, setFlashFrom] = useState("") // "" = the one day
  const [flash, setFlash] = useState<Flash | null>(null)

  const property = getCurrentProperty()
  const activeDataset = useMemo(
    () => datasets.find((d) => d.id === datasetId) || null,
    [datasets, datasetId],
  )

  const reload = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [ds, list, pk] = await Promise.all([
        call<Dataset[]>("kamra.custom_reports.list_report_datasets", { property }),
        call<SavedReport[]>("kamra.custom_reports.list_custom_reports", { property }),
        call<Pack[]>("kamra.custom_reports.list_report_packs", { property }),
      ])
      setDatasets(ds)
      setSaved(list)
      setPacks(pk)
      if (!datasetId && ds[0]) {
        setDatasetId(ds[0].id)
        setSelectedCols(ds[0].columns.map((c) => c.id))
        setTitle(ds[0].label)
      }
    } catch (e) {
      setError((e as Error).message || t("Could not load reports."))
    } finally {
      setLoading(false)
    }
  }, [property, datasetId, t])

  useEffect(() => {
    reload()
  }, [reload])

  useEffect(() => {
    if (tab !== "flash") return
    let active = true
    setFlash(null)
    call<Flash>("kamra.reports.manager_flash", {
      property,
      date: flashDate || undefined,
      from_date: flashFrom && (!flashDate || flashFrom < flashDate) ? flashFrom : undefined,
    })
      .then(d => { if (active) setFlash(d) })
      .catch((e) => { if (active) setError((e as Error).message) })
    return () => { active = false }
  }, [tab, flashDate, flashFrom, property])

  function resetBuilder(ds?: Dataset) {
    const d = ds || datasets[0]
    setEditName(null)
    setTitle(d?.label || "")
    setDatasetId(d?.id || "")
    setSelectedCols(d?.columns.map((c) => c.id) || [])
    setFilters([])
    setGroupBy("")
    setIsShared(false)
    setScheduleFrequency("Off")
    setScheduleTime("07:00")
    setScheduleWeekday("Mon")
    setRecipients("")
    setPreview(null)
    setSummary(null)
  }

  async function openSaved(row: SavedReport) {
    if (row.dataset.startsWith("pack:")) return openPack(row.dataset, row.name)
    setBusy(true)
    setError(null)
    try {
      const def = await call<{
        name: string
        title: string
        dataset: string
        columns: string[]
        filters: FilterRow[]
        group_by: string[]
        is_shared: boolean
        schedule_frequency: string
        schedule_time: string
        schedule_weekday: string
        recipients: string
      }>("kamra.custom_reports.get_custom_report", { name: row.name, property })
      setEditName(def.name)
      setTitle(def.title)
      setDatasetId(def.dataset)
      setSelectedCols(def.columns)
      setFilters(def.filters || [])
      setGroupBy(def.group_by?.[0] || "")
      setIsShared(def.is_shared)
      setScheduleFrequency(def.schedule_frequency || "Off")
      setScheduleTime(def.schedule_time || "07:00")
      setScheduleWeekday(def.schedule_weekday || "Mon")
      setRecipients(def.recipients || "")
      setPreview(null)
      setSummary(null)
      setTab("builder")
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  function onDatasetChange(id: string) {
    const d = datasets.find((x) => x.id === id)
    setDatasetId(id)
    if (d) {
      setSelectedCols(d.columns.map((c) => c.id))
      if (!editName) setTitle(d.label)
    }
    setGroupBy("")
    setPreview(null)
    setSummary(null)
  }

  function toggleCol(id: string) {
    setSelectedCols((prev) =>
      prev.includes(id) ? prev.filter((c) => c !== id) : [...prev, id],
    )
  }

  async function runPreview(
    format: "json" | "csv" | "html" = "json",
    drill?: { field: string; value: string },
  ) {
    if (!datasetId) return
    setBusy(true)
    setError(null)
    try {
      // Always send the builder's current state (no saved `name`): the
      // server would otherwise run the saved definition and ignore edits.
      const active = filters.filter((f) => f.field && f.value !== "")
      const res = await call<RunPayload & { format?: string; content?: string; filename?: string }>(
        "kamra.custom_reports.run_custom_report",
        {
          property,
          dataset: datasetId,
          from_date: fromDate,
          to_date: toDate,
          columns: JSON.stringify(
            groupBy && !selectedCols.includes(groupBy) ? [groupBy, ...selectedCols] : selectedCols,
          ),
          filters: JSON.stringify(drill ? [...active, { ...drill, op: "=" }] : active),
          group_by: JSON.stringify(groupBy && !drill ? [groupBy] : []),
          format,
          lang: serverLang(language),
        },
      )
      if (title.trim()) res.title = title.trim()
      if (drill) {
        res.title = `${res.title} · ${drill.value}`
        setSummary(preview)
      } else if (format === "json") {
        setSummary(null)
      }
      if (format === "csv" && res.content) {
        downloadText(res.filename || "report.csv", res.content, "text/csv")
      } else if (format === "html" && res.content) {
        const w = window.open("", "_blank")
        if (w) {
          w.document.write(res.content)
          w.document.close()
        }
      } else {
        setPreview(res as RunPayload)
      }
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function openPack(pack: string, name?: string) {
    setBusy(true)
    setError(null)
    try {
      const res = await call<{ content: string }>(
        name ? "kamra.custom_reports.run_custom_report" : "kamra.custom_reports.run_report_pack",
        { property, pack, name, from_date: fromDate, to_date: toDate, format: "html", lang: serverLang(language) },
      )
      const w = window.open("", "_blank")
      if (w) {
        w.document.write(res.content)
        w.document.close()
      }
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function emailPack(pack: Pack) {
    const to = window.prompt(t("Email addresses (comma-separated)"), "")
    if (!to) return
    setBusy(true)
    setError(null)
    try {
      await call("kamra.custom_reports.email_custom_report", {
        property, recipients: to, dataset: pack.id,
        from_date: fromDate, to_date: toDate, lang: serverLang(language),
      })
      window.alert(t("Report emailed."))
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function schedulePack(pack: Pack) {
    const to = window.prompt(t("Email this pack every Monday at 07:00 to (comma-separated)"), "")
    if (!to) return
    setBusy(true)
    setError(null)
    try {
      await call("kamra.custom_reports.save_custom_report", {
        property, title: translate(pack.label), dataset: pack.id, is_shared: 1,
        schedule_frequency: "Weekly", schedule_weekday: "Mon", schedule_time: "07:00",
        recipients: to,
        lang: serverLang(language),
      })
      await reload()
      setTab("saved")
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function saveReport() {
    if (!datasetId || !title.trim()) return
    setBusy(true)
    setError(null)
    try {
      const savedDef = await call<{ name: string }>("kamra.custom_reports.save_custom_report", {
        property,
        name: editName || undefined,
        title: title.trim(),
        dataset: datasetId,
        columns: JSON.stringify(selectedCols),
        filters: JSON.stringify(filters.filter((f) => f.field && f.value !== "")),
        group_by: JSON.stringify(groupBy ? [groupBy] : []),
        is_shared: isShared ? 1 : 0,
        schedule_frequency: scheduleFrequency,
        schedule_time: scheduleTime,
        schedule_weekday: scheduleWeekday,
        recipients,
        lang: serverLang(language),
      })
      setEditName(savedDef.name)
      await reload()
      setTab("saved")
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function removeReport(name: string) {
    if (!window.confirm(t("Delete this saved report?"))) return
    setBusy(true)
    try {
      await call("kamra.custom_reports.delete_custom_report", { name, property })
      await reload()
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function emailNow(name?: string) {
    const to = window.prompt(t("Email addresses (comma-separated)"), recipients || "")
    if (!to) return
    setBusy(true)
    setError(null)
    try {
      await call("kamra.custom_reports.email_custom_report", {
        property,
        recipients: to,
        name: name || editName || undefined,
        dataset: name || editName ? undefined : datasetId,
        from_date: fromDate,
        to_date: toDate,
        columns: name || editName ? undefined : JSON.stringify(selectedCols),
        filters: name || editName
          ? undefined
          : JSON.stringify(filters.filter((f) => f.field && f.value !== "")),
        group_by: name || editName ? undefined : JSON.stringify(groupBy ? [groupBy] : []),
        lang: serverLang(language),
        attach_format: "csv",
      })
      await reload()
      window.alert(t("Report emailed."))
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  const tabs: { id: Tab; label: string }[] = [
    { id: "saved", label: t("My reports") },
    { id: "builder", label: t("New report") },
    { id: "packs", label: t("Department packs") },
    ...(roles.some((r) => FLASH_ROLES.includes(r)) ? [{ id: "flash" as Tab, label: t("Manager flash") }] : []),
  ]

  return (
    <div>
      <div className="mb-4 flex flex-wrap items-center justify-between gap-2 print:hidden">
        <h1 className="text-lg font-semibold">{t("Reports")}</h1>
        <div className="flex flex-wrap items-center gap-2">
          <Link
            to="/revenue-reports"
            className="rounded-lg border border-line px-3 py-1.5 text-sm text-secondary-ink hover:bg-canvas"
          >
            {t("Revenue Reports")}
          </Link>
          <Link
            to="/cashier/shift-report"
            className="rounded-lg border border-line px-3 py-1.5 text-sm text-secondary-ink hover:bg-canvas"
          >
            {t("Cashier shift report")}
          </Link>
          <Link
            to="/ledgers"
            className="rounded-lg border border-line px-3 py-1.5 text-sm text-secondary-ink hover:bg-canvas"
          >
            {t("Ledgers")}
          </Link>
          {canSeeVoids && (
            <Link
              to="/voids-allowances"
              className="rounded-lg border border-line px-3 py-1.5 text-sm text-secondary-ink hover:bg-canvas"
            >
              {t("Voids & Allowances")}
            </Link>
          )}
          <AppLink
            to="/accounting-export"
            className="rounded-lg border border-line px-3 py-1.5 text-sm text-secondary-ink hover:bg-canvas"
          >
            {t("Accounting export")}
          </AppLink>
        </div>
      </div>

      <div className="mb-4 flex gap-1 border-b border-line print:hidden">
        {tabs.map((x) => (
          <button
            key={x.id}
            type="button"
            onClick={() => {
              if (x.id === "builder" && tab !== "builder") resetBuilder(activeDataset || undefined)
              setTab(x.id)
            }}
            className={`px-3 py-2 text-sm font-medium ${
              tab === x.id
                ? "border-b-2 border-accent-control text-accent-ink"
                : "text-muted-ink hover:text-ink"
            }`}
          >
            {x.label}
          </button>
        ))}
      </div>

      {error && (
        <p className="mb-3 rounded-lg border border-critical-line bg-critical-subtle px-3 py-2 text-sm text-critical-ink">
          {error}
        </p>
      )}

      {tab === "saved" && (
        <div>
          <div className="mb-3 flex items-center justify-between">
            <p className="text-sm text-muted-ink">
              {t("Build a report, save it, run it again, or have {product} email it on a schedule.")}
            </p>
            <Button
              onClick={() => {
                resetBuilder()
                setTab("builder")
              }}
            >
              <Plus className="size-4" aria-hidden /> {t("New report")}
            </Button>
          </div>
          {loading ? (
            <p className="py-10 text-center text-muted-ink">{t("Loading…")}</p>
          ) : saved.length === 0 ? (
            <Card>
              <CardContent className="py-10 text-center text-sm text-muted-ink">
                {t("No saved reports yet. Create one from a dataset.")}
              </CardContent>
            </Card>
          ) : (
            <div className="overflow-x-auto rounded-xl border border-line bg-surface">
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b border-line text-left text-xs uppercase tracking-wider text-muted-ink">
                    <th className="px-3 py-2">{t("Title")}</th>
                    <th className="px-3 py-2">{t("Dataset")}</th>
                    <th className="px-3 py-2">{t("Schedule")}</th>
                    <th className="px-3 py-2">{t("Shared")}</th>
                    <th className="px-3 py-2 text-right">{t("Actions")}</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-line-subtle">
                  {saved.map((r) => (
                    <tr key={r.name}>
                      <td className="px-3 py-2 font-medium">{r.title}</td>
                      <td className="px-3 py-2 text-secondary-ink">{translate(r.dataset_label)}</td>
                      <td className="px-3 py-2 text-secondary-ink">
                        {r.schedule_frequency === "Off"
                          ? t("Off")
                          : r.schedule_frequency === "After night audit"
                            ? t("After night audit")
                            : `${translate(r.schedule_frequency)} · ${r.schedule_time}`}
                      </td>
                      <td className="px-3 py-2">{r.is_shared ? t("Yes") : t("No")}</td>
                      <td className="px-3 py-2">
                        <div className="flex justify-end gap-1">
                          <Button
                            variant="outline"
                            className="px-2 py-1 text-xs"
                            disabled={busy}
                            onClick={() => openSaved(r)}
                          >
                            {t("action|Open")}
                          </Button>
                          <Button
                            variant="outline"
                            className="px-2 py-1 text-xs"
                            disabled={busy}
                            onClick={() => emailNow(r.name)}
                          >
                            <Mail className="size-3.5" aria-hidden />
                          </Button>
                          {r.can_edit && (
                            <Button
                              variant="outline"
                              className="px-2 py-1 text-xs"
                              disabled={busy}
                              onClick={() => removeReport(r.name)}
                            >
                              <Trash2 className="size-3.5" aria-hidden />
                            </Button>
                          )}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {tab === "packs" && (
        <div>
          <div className="mb-3 flex flex-wrap items-end gap-2">
            <p className="mr-auto text-sm text-muted-ink">
              {t("One page per department. You see the parts your role can open.")}
            </p>
            <label className="text-xs text-muted-ink">
              {t("From")}
              <input
                type="date"
                className="ms-1 rounded-lg border border-control px-2 py-1"
                value={fromDate}
                onChange={(e) => e.target.value && setFromDate(e.target.value)}
              />
            </label>
            <label className="text-xs text-muted-ink">
              {t("To")}
              <input
                type="date"
                className="ms-1 rounded-lg border border-control px-2 py-1"
                value={toDate}
                onChange={(e) => e.target.value && setToDate(e.target.value)}
              />
            </label>
          </div>
          {!loading && packs.length === 0 && (
            <p className="text-sm text-muted-ink">{t("Your role has no reports.")}</p>
          )}
          <div className="grid gap-3 md:grid-cols-2">
            {packs.map((p) => (
              <Card key={p.id}>
                <CardHeader>
                  <CardTitle>{translate(p.label)}</CardTitle>
                </CardHeader>
                <CardContent className="space-y-3 text-sm">
                  <p className="text-muted-ink">{translate(p.description)}</p>
                  <ul className="list-disc ps-5 text-secondary-ink">
                    {p.sections.map((x) => (
                      <li key={x}>{translate(x)}</li>
                    ))}
                  </ul>
                  <div className="flex flex-wrap gap-2">
                    <Button disabled={busy} onClick={() => openPack(p.id)}>
                      <Printer className="size-4" aria-hidden /> {t("action|Open")}
                    </Button>
                    <Button variant="outline" disabled={busy} onClick={() => emailPack(p)}>
                      <Mail className="size-4" aria-hidden /> {t("Email now")}
                    </Button>
                    {canShare && (
                      <Button variant="outline" disabled={busy} onClick={() => schedulePack(p)}>
                        {t("Email every Monday")}
                      </Button>
                    )}
                  </div>
                </CardContent>
              </Card>
            ))}
          </div>
        </div>
      )}

      {tab === "builder" && (
        <div className="grid gap-4 lg:grid-cols-5">
          <Card className="lg:col-span-2 print:hidden">
            <CardHeader>
              <CardTitle>{editName ? t("Edit report") : t("New report")}</CardTitle>
            </CardHeader>
            <CardContent className="space-y-3 text-sm">
              <label className="block">
                <span className="text-xs uppercase tracking-wider text-muted-ink">{t("Title")}</span>
                <input
                  className="mt-1 w-full rounded-lg border border-control px-2 py-1.5"
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                />
              </label>
              <label className="block">
                <span className="text-xs uppercase tracking-wider text-muted-ink">{t("Dataset")}</span>
                <select
                  className="mt-1 w-full rounded-lg border border-control px-2 py-1.5"
                  value={datasetId}
                  onChange={(e) => onDatasetChange(e.target.value)}
                >
                  {datasets.map((d) => (
                    <option key={d.id} value={d.id}>
                      {translate(d.label)}
                    </option>
                  ))}
                </select>
                {activeDataset && (
                  <p className="mt-1 text-xs text-muted-ink">{translate(activeDataset.description)}</p>
                )}
              </label>
              <div className="flex gap-2">
                <label className="flex-1">
                  <span className="text-xs uppercase tracking-wider text-muted-ink">{t("From")}</span>
                  <input
                    type="date"
                    className="mt-1 w-full rounded-lg border border-control px-2 py-1.5"
                    value={fromDate}
                    onChange={(e) => e.target.value && setFromDate(e.target.value)}
                  />
                </label>
                <label className="flex-1">
                  <span className="text-xs uppercase tracking-wider text-muted-ink">{t("To")}</span>
                  <input
                    type="date"
                    className="mt-1 w-full rounded-lg border border-control px-2 py-1.5"
                    value={toDate}
                    onChange={(e) => e.target.value && setToDate(e.target.value)}
                  />
                </label>
              </div>

              {activeDataset && (
                <fieldset>
                  <legend className="text-xs uppercase tracking-wider text-muted-ink">
                    {t("Columns")}
                  </legend>
                  <div className="mt-1 max-h-40 space-y-1 overflow-y-auto rounded-lg border border-line p-2">
                    {activeDataset.columns.map((c) => (
                      <label key={c.id} className="flex items-center gap-2">
                        <input
                          type="checkbox"
                          checked={selectedCols.includes(c.id)}
                          onChange={() => toggleCol(c.id)}
                        />
                        <span>{translate(c.label)}</span>
                      </label>
                    ))}
                  </div>
                </fieldset>
              )}

              <fieldset>
                <legend className="text-xs uppercase tracking-wider text-muted-ink">
                  {t("Filters")}
                </legend>
                <div className="mt-1 space-y-2">
                  {filters.map((f, i) => (
                    <div key={i} className="flex gap-1">
                      <select
                        className="w-1/3 rounded border border-control px-1 py-1"
                        value={f.field}
                        onChange={(e) => {
                          const next = [...filters]
                          next[i] = { ...f, field: e.target.value }
                          setFilters(next)
                        }}
                      >
                        <option value="">{t("Field")}</option>
                        {activeDataset?.columns.map((c) => (
                          <option key={c.id} value={c.id}>
                            {translate(c.label)}
                          </option>
                        ))}
                      </select>
                      <select
                        className="w-1/4 rounded border border-control px-1 py-1"
                        value={f.op}
                        onChange={(e) => {
                          const next = [...filters]
                          next[i] = { ...f, op: e.target.value }
                          setFilters(next)
                        }}
                      >
                        {(activeDataset?.filter_ops || ["=", "contains"]).map((op) => (
                          <option key={op} value={op}>
                            {op}
                          </option>
                        ))}
                      </select>
                      <input
                        className="flex-1 rounded border border-control px-1 py-1"
                        value={f.value}
                        onChange={(e) => {
                          const next = [...filters]
                          next[i] = { ...f, value: e.target.value }
                          setFilters(next)
                        }}
                      />
                      <button
                        type="button"
                        className="px-1 text-muted-ink hover:text-critical-text"
                        onClick={() => setFilters(filters.filter((_, j) => j !== i))}
                      >
                        ×
                      </button>
                    </div>
                  ))}
                  <Button
                    variant="outline"
                    className="px-2 py-1 text-xs"
                    type="button"
                    onClick={() =>
                      setFilters([...filters, { field: "", op: "contains", value: "" }])
                    }
                  >
                    {t("Add filter")}
                  </Button>
                </div>
              </fieldset>

              <label className="block">
                <span className="text-xs uppercase tracking-wider text-muted-ink">
                  {t("Group by")}
                </span>
                <select
                  className="mt-1 w-full rounded-lg border border-control px-2 py-1.5"
                  value={groupBy}
                  onChange={(e) => setGroupBy(e.target.value)}
                >
                  <option value="">{t("None")}</option>
                  {activeDataset?.columns
                    .filter((c) => c.type !== "number")
                    .map((c) => (
                      <option key={c.id} value={c.id}>
                        {translate(c.label)}
                      </option>
                    ))}
                </select>
              </label>

              {canShare && (
                <label className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    checked={isShared}
                    onChange={(e) => setIsShared(e.target.checked)}
                  />
                  <span>{t("Share with property")}</span>
                </label>
              )}

              {canShare && (
                <div className="space-y-2 rounded-lg border border-line p-2">
                  <p className="text-xs uppercase tracking-wider text-muted-ink">
                    {t("Email schedule")}
                  </p>
                  <select
                    className="w-full rounded border border-control px-2 py-1.5"
                    value={scheduleFrequency}
                    onChange={(e) => setScheduleFrequency(e.target.value)}
                  >
                    <option value="Off">{t("Off")}</option>
                    <option value="Daily">{t("Daily")}</option>
                    <option value="Weekly">{t("Weekly")}</option>
                    <option value="Monthly">{t("Monthly")}</option>
                    <option value="After night audit">{t("After night audit")}</option>
                  </select>
                  {scheduleFrequency !== "Off" && (
                    <>
                      {scheduleFrequency !== "After night audit" && <input
                        type="time"
                        className="w-full rounded border border-control px-2 py-1.5"
                        value={scheduleTime}
                        onChange={(e) => setScheduleTime(e.target.value)}
                      />}
                      {scheduleFrequency === "Weekly" && (
                        <select
                          className="w-full rounded border border-control px-2 py-1.5"
                          value={scheduleWeekday}
                          onChange={(e) => setScheduleWeekday(e.target.value)}
                        >
                          {["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].map((d) => (
                            <option key={d} value={d}>
                              {translate(d)}
                            </option>
                          ))}
                        </select>
                      )}
                      <input
                        className="w-full rounded border border-control px-2 py-1.5"
                        placeholder={t("Recipients (comma-separated emails)")}
                        value={recipients}
                        onChange={(e) => setRecipients(e.target.value)}
                      />
                    </>
                  )}
                </div>
              )}

              <div className="flex flex-wrap gap-2 pt-1">
                <Button disabled={busy} onClick={() => runPreview("json")}>
                  {t("Preview")}
                </Button>
                <Button variant="outline" disabled={busy} onClick={() => runPreview("csv")}>
                  {t("CSV")}
                </Button>
                <Button variant="outline" disabled={busy} onClick={() => runPreview("html")}>
                  <Printer className="size-4" aria-hidden /> {t("Print")}
                </Button>
                <Button variant="outline" disabled={busy} onClick={() => emailNow()}>
                  <Mail className="size-4" aria-hidden /> {t("Email")}
                </Button>
                <Button disabled={busy || !title.trim()} onClick={saveReport}>
                  {t("Save")}
                </Button>
              </div>
            </CardContent>
          </Card>

          <Card className="lg:col-span-3">
            <CardHeader>
              <CardTitle>
                {preview
                  ? `${preview.title} · ${preview.row_count} ${t("rows")}`
                  : t("Preview")}
              </CardTitle>
            </CardHeader>
            <CardContent className="overflow-x-auto">
              {summary && (
                <Button
                  variant="outline"
                  className="mb-2 px-2 py-1 text-xs"
                  onClick={() => {
                    setPreview(summary)
                    setSummary(null)
                  }}
                >
                  ← {t("Back to summary")}
                </Button>
              )}
              {preview && groupBy && !summary && (
                <p className="mb-2 text-xs text-muted-ink">
                  {t("Click a row to see the rows behind it.")}
                </p>
              )}
              {!preview && (
                <p className="py-8 text-center text-sm text-muted-ink">
                  {t("Choose columns and press Preview.")}
                </p>
              )}
              {preview?.notice && (
                <div
                  role="status"
                  className="mb-3 flex flex-wrap items-center gap-2 rounded-lg border border-info-line bg-info-subtle px-3 py-2 text-xs text-info-ink"
                >
                  <span>{translate(preview.notice.message)}</span>
                  {preview.notice.link_url && preview.notice.link_label && (
                    <a href={preview.notice.link_url} className="font-medium underline">
                      {translate(preview.notice.link_label)}
                    </a>
                  )}
                </div>
              )}
              {preview && (
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b border-line text-start text-xs uppercase tracking-wider text-muted-ink">
                      {preview.columns.map((c) => (
                        <th key={c.id} className="px-2 py-1.5 whitespace-nowrap">
                          {translate(c.label)}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-line-subtle">
                    {preview.rows.slice(0, 200).map((row, i) => {
                      const key = groupBy && !summary ? row[groupBy] : null
                      // ponytail: null group keys aren't drillable; "=" can't match an empty value
                      const drill = key == null || busy ? undefined : () =>
                        runPreview("json", { field: groupBy, value: String(key) })
                      return (
                      <tr
                        key={i}
                        onClick={drill}
                        className={drill ? "cursor-pointer hover:bg-canvas" : undefined}
                      >
                        {preview.columns.map((c) => (
                          <td key={c.id} className="px-2 py-1.5 whitespace-nowrap">
                            {row[c.id] == null ? "" : String(row[c.id])}
                          </td>
                        ))}
                      </tr>
                      )
                    })}
                  </tbody>
                  {preview.totals && preview.columns.length > 0 && (() => {
                    let labelled = false
                    return (
                      <tfoot>
                        <tr className="border-t border-line font-semibold">
                          {preview.columns.map((c) => {
                            if (Object.prototype.hasOwnProperty.call(preview.totals!, c.id)) {
                              return (
                                <td key={c.id} className="px-2 py-1.5 whitespace-nowrap tabular-nums">
                                  {String(preview.totals![c.id])}
                                </td>
                              )
                            }
                            if (!labelled) {
                              labelled = true
                              return (
                                <td key={c.id} className="px-2 py-1.5 whitespace-nowrap">
                                  {translate(preview.totals_label ?? "Total")}
                                </td>
                              )
                            }
                            return <td key={c.id} className="px-2 py-1.5" />
                          })}
                        </tr>
                      </tfoot>
                    )
                  })()}
                </table>
              )}
              {preview?.truncated && (
                <p className="mt-2 text-xs text-warning-ink">
                  {t("Showing the first {n} rows.", { n: preview.row_count })}
                </p>
              )}
            </CardContent>
          </Card>
        </div>
      )}

      {tab === "flash" && (
        <FlashPanel
          d={flash}
          date={flashDate || flash?.report_date || flash?.periods?.today?.to_date || ""}
          setDate={setFlashDate}
          from={flashFrom}
          setFrom={setFlashFrom}
          t={t}
        />
      )}
    </div>
  )
}

function FlashPanel(props: {
  d: Flash | null
  date: string
  setDate: (v: string) => void
  from: string
  setFrom: (v: string) => void
  t: (k: string, vars?: Record<string, string | number>) => string
}) {
  const { d, date, setDate, from, setFrom, t } = props
  const rootRef = useRef<HTMLDivElement>(null)
  const [printWidth, setPrintWidth] = useState<PrintWidth>("narrow")
  useEffect(() => {
    if (rootRef.current) setPrintWidth(measureWidth(rootRef.current))
  }, [d, date, from])
  if (!d) return <p className="py-10 text-center text-muted-ink">{t("Loading…")}</p>
  const day = d.periods?.today
  const todayData = d.today
  const ranged = !!d.from_date && d.from_date !== d.date

  return (
    <div ref={rootRef}>
      {d.outlet_warning && <p role="status">{d.outlet_warning.message}</p>}
      <p className="mb-2 text-sm">{t("Report date")} · {formatDate(d.report_date ?? day?.to_date)} · {t("Business date")} · {formatDate(d.business_date)} · <strong>{day ? <BasisBadge status={day.status} /> : d.basis === "actual" ? t("Actual") : t("Projected")}</strong></p>
      <div className="mb-4 flex flex-wrap items-start justify-end gap-2 print:hidden">
        <PrintOrientationControl reportKey="reports" width={printWidth} />
        <input
          type="date"
          aria-label={t("From")}
          className="min-w-0 flex-1 rounded-lg border border-control bg-surface px-2 py-1.5 text-sm sm:flex-none"
          value={from || date}
          max={date}
          onChange={(e) => setFrom(e.target.value === date ? "" : e.target.value)}
        />
        <span className="self-center text-sm text-muted-ink">→</span>
        <input
          type="date"
          aria-label={t("Report date")}
          className="min-w-0 flex-1 rounded-lg border border-control bg-surface px-2 py-1.5 text-sm sm:flex-none"
          value={date}
          onChange={(e) => e.target.value && setDate(e.target.value)}
        />
        <Button variant="outline" onClick={() => printWithOrientation({ reportKey: "reports", root: rootRef.current ?? undefined })}>
          <Printer className="size-4" aria-hidden /> {t("Print")}
        </Button>
      </div>
      {d.periods?.today ? <CanonicalFlash d={d} day={d.periods.today} /> : <>
      <div className="mb-4 grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5">
        <Stat
          label={t("Occupancy")}
          value={`${todayData?.occupancy_pct ?? 0}%`}
          sub={t(
            todayData?.occupancy_basis === "in_house"
              ? "{occupied} of {available} rooms (in house)"
              : "{occupied} of {available} rooms (posted)",
            { occupied: todayData?.rooms_occupied ?? 0, available: todayData?.available_rooms ?? 0 },
          )}
        />
        <Stat
          label={t("ADR")}
          value={`${cur()}${inr(todayData?.adr ?? 0)}`}
          sub={todayData?.projected_adr != null
            ? t("projected {v} (in house)", { v: `${cur()}${inr(todayData.projected_adr)}` })
            : t("room rate / room sold")}
        />
        <Stat
          label={t("RevPAR")}
          value={`${cur()}${inr(todayData?.revpar ?? 0)}`}
          sub={todayData?.projected_revpar != null
            ? t("projected {v} (in house)", { v: `${cur()}${inr(todayData.projected_revpar)}` })
            : t("room rev / room")}
        />
        <Stat
          label={t("RevPAX")}
          value={`${cur()}${inr(todayData?.revpax ?? 0)}`}
          sub={t("total spend / guest · {pax} pax", { pax: todayData?.pax ?? 0 })}
        />
        <Stat
          label={ranged ? t("Revenue") : t("Revenue (day)")}
          value={`${cur()}${inr(todayData?.total_revenue ?? 0)}`}
          sub={t("room {room} · F&B {fnb} · other {other} · allowances {allowances}", {
            room: `${cur()}${inr(todayData?.room_revenue ?? 0)}`,
            fnb: `${cur()}${inr(todayData?.fnb_revenue ?? 0)}`,
            other: `${cur()}${inr(todayData?.other_revenue ?? 0)}`,
            allowances: `${cur()}${inr(todayData?.allowances ?? 0)}`,
          })}
        />
      </div>
      <div>
        <Card>
          <CardHeader>
            <CardTitle>{t("Last 14 days")}</CardTitle>
          </CardHeader>
          <CardContent><FlashTrend flash={d} /></CardContent>
        </Card>
      </div>
      </>}
      <div className="mt-4 grid gap-4 lg:grid-cols-2">
          {d.movement && <Card>
            <CardHeader>
              <CardTitle>{t("Movement")}</CardTitle>
            </CardHeader>
            <CardContent className="grid grid-cols-2 gap-2 text-sm">
              <div>
                {t("Arrivals")}{" "}
                <span className="float-right font-medium">{d.movement?.arrivals}</span>
              </div>
              <div>
                {t("Departures")}{" "}
                <span className="float-right font-medium">{d.movement?.departures}</span>
              </div>
              <div>
                {t("In-house")}{" "}
                <span className="float-right font-medium">{d.movement?.in_house}</span>
              </div>
              <div>
                {t("No-shows")}{" "}
                <span className="float-right font-medium">{d.movement?.no_shows}</span>
              </div>
            </CardContent>
          </Card>}
          {d.collections && <Card>
            <CardHeader>
              <CardTitle>{t("Collections")}</CardTitle>
            </CardHeader>
            <CardContent className="text-sm">
              {(d.collections?.modes ?? []).length === 0 && (
                <p className="text-muted-ink">{t("Nothing collected yet.")}</p>
              )}
              {(d.collections?.modes ?? []).map((m) => (
                <div key={m.mode} className="flex justify-between py-0.5">
                  <span>
                    {translate(m.mode)} · {m.txns}
                  </span>
                  <span>
                    {cur()}
                    {inr(m.total)}
                  </span>
                </div>
              ))}
              <div className="mt-1 flex justify-between border-t border-line pt-1 font-medium">
                <span>{t("Total")}</span>
                <span>
                  {cur()}
                  {inr(d.collections?.grand_total ?? 0)}
                </span>
              </div>
            </CardContent>
          </Card>}
      </div>
    </div>
  )
}

function CanonicalFlash({ d, day }: { d: Flash; day: PeriodPayload }) {
  const { t } = useT()
  const periods = [day, d.periods?.mtd, d.periods?.ytd].filter((p): p is PeriodPayload => !!p)
  const amount = (n: number) => fmtAmount(n, day.currency)
  const rooms = day.rooms
  const lines = (entries: [string, number][]) => entries.map(([label, n]) => ({ label: t(label), value: amount(n) }))
  const cards = [
    { title: "Earned room revenue", value: amount(rooms.earned), items: lines([
      ["Billed in period", rooms.billed], ["Less: Billed ahead for future nights", -rooms.deferral.billed_ahead],
      ["Plus: Released from prior billing", rooms.deferral.released],
    ]) },
    { title: "Total Operating Revenue", value: amount(day.total_revenue), items: lines([
      ...day.departments.map((r): [string, number] => [r.name, r.net]),
      ["Allowances", Object.values(day.allowances).reduce((sum, n) => sum + n, 0)],
    ]) },
    { title: "Occupancy", value: rooms.occupancy_pct + "%", items: [
      { label: t("Occupied"), value: rooms.occupied },
      { label: t("Sellable rooms"), value: day.supply.sellable },
    ] },
    { title: "ADR", value: amount(rooms.adr), items: [
      { label: t("Earned room revenue"), value: amount(rooms.earned) },
      { label: t("Rooms sold"), value: rooms.sold },
    ] },
    { title: "RevPAR", value: amount(rooms.revpar), items: [
      { label: t("Earned room revenue"), value: amount(rooms.earned) },
      { label: t("Sellable rooms"), value: day.supply.sellable },
    ] },
  ]
  return <section className="space-y-4">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <p>{t("Available (USALI)")} · {day.supply.usali}　{t("Sellable rooms")} · {day.supply.sellable}</p>
      <RevenueBasisBadge basis={day.revenue_basis} />
    </div>
    <div className="grid gap-3 md:grid-cols-3">
      {cards.map(card => <div key={card.title} className="relative [&_button[aria-haspopup=dialog]]:after:absolute [&_button[aria-haspopup=dialog]]:after:inset-0">
        <KpiCard title={t(card.title)} value={card.value} basis={day.currency} status={day.status}
          reconciliation={{ steps: [], items: card.items }} />
      </div>)}
    </div>
    <DepartmentTable periods={periods} />
    <FlashOutlets day={day} />
    <RevenueBridge period={day} />
    <FlashTrend flash={d} />
  </section>
}

type FlashTrendRow = Day | TrendDay | PeriodPayload

function trendDate(row: FlashTrendRow) {
  return "date" in row ? row.date : row.to_date
}

function FlashTrend({ flash }: { flash: Flash }) {
  const { t } = useT()
  const end = flash.report_date ?? flash.periods?.today?.to_date ?? flash.date
  const dates = useMemo(() => Array.from({ length: 14 }, (_, i) =>
    new Date(Date.parse(end) - (13 - i) * 864e5).toISOString().slice(0, 10)), [end])
  const [extra, setExtra] = useState<FlashTrendRow[]>([])
  const property = getCurrentProperty()
  useEffect(() => {
    let active = true
    setExtra([])
    const supplied = new Set((flash.trend ?? []).map(trendDate))
    if (dates.some(date => !supplied.has(date))) {
      call<Flash>("kamra.reports.manager_flash", { property, from_date: dates[0], date: end })
        .then(d => { if (active) setExtra(d.trend ?? []) })
        .catch((e: Error) => { if (active) setExtra(dates.map(date => ({ date, period: null, reason: e.message }))) })
    }
    return () => { active = false }
  }, [dates, end, flash, property])
  const rows = new Map([...extra, ...(flash.trend ?? [])].map(r => [trendDate(r), r]))
  const day = flash.periods?.today
  if (day?.from_date === end && day.to_date === end) {
    const current = rows.get(end)
    if (!current || !("period" in current && current.period)) rows.set(end, day)
  }
  const days = dates.map(date => rows.get(date) ?? { date, period: null, reason: "No data" })
  if (!days.some(r => "rooms_sold" in r)) {
    return <TrendTable days={days.map(r => "period" in r ? r : { date: trendDate(r), period: r as PeriodPayload })} />
  }
  return <div className="overflow-x-auto"><table className="w-full text-sm"><caption>{t("Daily performance")}</caption>
    <thead><tr>{["Date", "Rooms sold", "Occupancy %", "Room revenue", "Food & Beverage", "Total revenue", "ADR", "RevPAR", "TRevPAR", "Status"].map(k => <th key={k}>{t(k)}</th>)}</tr></thead>
    <tbody>{days.map(row => {
      const date = trendDate(row)
      const p = "rooms" in row ? row : "period" in row ? row.period : null
      const legacy = "rooms_sold" in row ? row : null
      const reason = legacy ? legacy.outlet_warning?.message ?? (legacy.total_revenue == null ? "Outlet totals unavailable" : "") : "reason" in row ? row.reason : ""
      const numbers = [legacy?.room_revenue ?? p?.rooms.earned, legacy?.fnb_revenue ?? (p && !("outletUnavailable" in row && row.outletUnavailable) ? p.outlets.reduce((sum, o) => sum + o.net, 0) : null),
        legacy?.total_revenue ?? p?.total_revenue, legacy?.adr ?? p?.rooms.adr, legacy?.revpar ?? p?.rooms.revpar, legacy?.trevpar ?? p?.trevpar]
      return <tr key={date}><th><time dateTime={date}>{date}</time></th>
        {[legacy?.rooms_sold ?? p?.rooms.sold, legacy?.occupancy_pct ?? p?.rooms.occupancy_pct, ...numbers.map(n => n == null ? "—" : fmtAmount(n, p?.currency))].map((v,i) =>
          <td key={i} className="text-end tabular-nums">{v ?? "—"}</td>)}
        <td><BasisBadge status={p?.status ?? (legacy ? date < flash.business_date ? "closed" : "open" : "unavailable")} />
          {reason && <small className="block rounded bg-warning-subtle text-warning-ink">{t(reason)}</small>}</td></tr>
    })}</tbody></table></div>
}

// The base table derives tender balance and always formats average_check.
// Preserve the supplied ledger balance and the zero-cover state when those differ.
function FlashOutlets({ day }: { day: PeriodPayload }) {
  const { t, lang } = useT()
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set())
  const rows: (OutletSalesRow & { unreconciled_balance?: number })[] = day.outlets
  if (rows.every(r => r.covers > 0 && r.unreconciled_balance == null)) return <OutletSalesTable period={day} />
  const amount = (n: number) => fmtAmount(n, day.currency)
  const detail = (label: string, value: string) => <div key={label} className="flex justify-between">
    <dt>{t(label)}</dt><dd className="text-end tabular-nums">{value}</dd></div>
  return <div className="overflow-x-auto"><table className="w-full"><thead><tr>
    <th>{t("Outlet")} ({day.currency})</th>{["Net", "Tax (VAT)", "Gross"].map(k => <th key={k} className="text-end">{t(k)}</th>)}
  </tr></thead>{rows.map(r => {
    const open = expanded.has(r.outlet)
    const balance = r.unreconciled_balance ?? roundMoney(r.gross - r.tenders.reduce((s,v) => s + v.amount, 0), day.currency)
    const values: [string, string][] = [
      ["Food", amount(r.food)], ["Non-Alcoholic Beverage", amount(r.non_alcoholic_beverage)], ["Alcohol", amount(r.alcohol)],
      ["Other", amount(r.other)], ["Unclassified", amount(r.unclassified)], ["Bills", r.bills.toLocaleString(lang)],
      ["Covers", r.covers.toLocaleString(lang)], ["Average check", r.covers ? amount(r.average_check) : "—"],
      ["Net per cover", r.covers ? amount(r.net / r.covers) : "—"], ["Item Discounts", amount(r.item_discount)], ["Order Discounts", amount(r.order_discount)],
    ]
    const tenders = new Map<string, number>()
    for (const tender of r.tenders) tenders.set(tender.mode, (tenders.get(tender.mode) ?? 0) + tender.amount)
    return <tbody key={r.outlet}><tr><th><button type="button" aria-expanded={open} onClick={() => {
      const next = new Set(expanded)
      if (open) next.delete(r.outlet)
      else next.add(r.outlet)
      setExpanded(next)
    }}>{r.outlet}</button></th>{[r.net,r.tax,r.gross].map((n,i) => <td key={i} className="text-end tabular-nums">{amount(n)}</td>)}</tr>
    {open && <tr><td colSpan={4}><dl>{values.map(([k,v]) => detail(k,v))}</dl><h3>{t("Tender mix")}</h3>
      <dl>{Array.from(tenders, ([k,v]) => detail(k, amount(v)))}{balance !== 0 && detail("Unreconciled Balance", amount(balance))}</dl></td></tr>}</tbody>
  })}</table></div>
}
