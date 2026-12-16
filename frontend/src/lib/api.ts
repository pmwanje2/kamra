// Thin client for Kamra's whitelisted API. Session-cookie auth via
// Frappe's /api/method/login; unauthenticated calls surface as 401/403
// and the shell shows the login screen.

// The served boot page injects the session's CSRF token as window.csrf_token
// (see kamra/www/kamra.py). Frappe enforces it on POSTs from a logged-in
// session; guests and the dev server (ignore_csrf) don't need it.
import { htmlToText } from "./utils"
import { t as translate } from "./i18n"
import { getLang } from "./dir"
import { whiteLabel } from "./brand"
import type { NightPrice } from "./nightPrices"
import type { DiscountArgs, DiscountGovernance, DiscountReason } from "./reservationDiscount"

function csrfToken(): string | undefined {
  const t = (window as unknown as { csrf_token?: string }).csrf_token
  return t && t !== "None" ? t : undefined
}

/** Fetch the session's current CSRF token into window.csrf_token. Signing in
 *  or out in another tab rotates it, and every POST from this tab is then
 *  refused with a 400 CSRFTokenError until the token is refreshed. Resolves
 *  false when there is no session any more. */
async function refreshCsrfToken(): Promise<boolean> {
  try {
    const res = await fetch("/api/method/kamra.api.csrf_token", { credentials: "include" })
    const token = res.ok ? ((await res.json()) as { message?: string | null }).message : null
    ;(window as unknown as { csrf_token?: string }).csrf_token = token ?? undefined
    return Boolean(token)
  } catch {
    return false
  }
}

const isCsrfError = (status: number, body: string) =>
  status === 400 && body.includes("CSRFTokenError")

export const LOGOUT_REDIRECT_URL = "/login?redirect-to=/hotel&signed-out=1"
export type SessionChangeKind = "logout" | "login" | "changed"

const SESSION_EVENT_KEY = "kamra_session_event"
const PROPERTY_KEY = "kamra_property"
const PROPERTY_USER_KEY = "kamra_property_user"

function safeGetStorage(key: string): string | null {
  try {
    return typeof localStorage !== "undefined" ? localStorage.getItem(key) : null
  } catch {
    return null
  }
}

function safeSetStorage(key: string, value: string): void {
  try {
    if (typeof localStorage !== "undefined") localStorage.setItem(key, value)
  } catch {
    /* private mode / quota / restricted storage */
  }
}

function safeRemoveStorage(key: string): void {
  try {
    if (typeof localStorage !== "undefined") localStorage.removeItem(key)
  } catch {
    /* ignore */
  }
}
const TAB_ID =
  typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
    ? crypto.randomUUID()
    : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`

let sessionChannel: BroadcastChannel | null = null
let sessionChannelCtor: typeof BroadcastChannel | undefined
function getSessionChannel(): BroadcastChannel | null {
  if (typeof BroadcastChannel === "undefined") {
    sessionChannel = null
    sessionChannelCtor = undefined
    return null
  }
  if (!sessionChannel || sessionChannelCtor !== BroadcastChannel) {
    try { sessionChannel?.close() } catch { /* ignore */ }
    sessionChannelCtor = BroadcastChannel
    sessionChannel = new BroadcastChannel("kamra-session")
  }
  return sessionChannel
}

type SessionMessage = { type: SessionChangeKind; tabId?: string; nonce?: string }

function parseSessionMessage(raw: unknown): SessionMessage | null {
  if (raw === "logout" || raw === "login" || raw === "changed") return { type: raw }
  let value: unknown = raw
  if (typeof raw === "string") {
    try { value = JSON.parse(raw) } catch { return null }
  }
  if (!value || typeof value !== "object") return null
  const msg = value as { type?: unknown; tabId?: unknown; nonce?: unknown }
  if (msg.type !== "logout" && msg.type !== "login" && msg.type !== "changed") return null
  return {
    type: msg.type,
    tabId: typeof msg.tabId === "string" ? msg.tabId : undefined,
    nonce: typeof msg.nonce === "string" ? msg.nonce : undefined,
  }
}

function announceSessionChange(kind: SessionChangeKind = "changed") {
  if (kind !== "logout") void refreshCsrfToken()
  const payload = {
    type: kind,
    tabId: TAB_ID,
    nonce: `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`,
    at: Date.now(),
  }
  try {
    getSessionChannel()?.postMessage(payload)
  } catch {
    /* ignore */
  }
  safeSetStorage(SESSION_EVENT_KEY, JSON.stringify(payload))
}

/** Subscribe to cross-tab sign-out and user-switch notifications via
 *  BroadcastChannel with a localStorage `storage` event fallback. */
export function subscribeSessionChange(onChange: (kind: SessionChangeKind) => void): () => void {
  const seenNonces = new Set<string>()
  const handle = (raw: unknown) => {
    const msg = parseSessionMessage(raw)
    if (!msg) return
    if (msg.tabId && msg.tabId === TAB_ID) return
    if (msg.nonce) {
      if (seenNonces.has(msg.nonce)) return
      seenNonces.add(msg.nonce)
      if (seenNonces.size > 64) {
        const first = seenNonces.values().next().value
        if (first !== undefined) seenNonces.delete(first)
      }
    }
    if (msg.type === "logout") {
      clearCurrentProperty()
      ;(window as unknown as { csrf_token?: string }).csrf_token = undefined
      try { sessionStorage.removeItem("kamra:app") } catch { /* ignore */ }
    } else {
      confirmedProperty = ""
      void refreshCsrfToken()
    }
    onChange(msg.type)
  }

  let channel: BroadcastChannel | null = null
  const onMessage = (event: MessageEvent) => handle(event.data)
  if (typeof BroadcastChannel !== "undefined") {
    try {
      channel = new BroadcastChannel("kamra-session")
      channel.addEventListener("message", onMessage)
    } catch {
      channel = null
    }
  }

  const onStorage = (event: StorageEvent) => {
    if (event.key === SESSION_EVENT_KEY && event.newValue) handle(event.newValue)
  }
  window.addEventListener("storage", onStorage)

  return () => {
    window.removeEventListener("storage", onStorage)
    if (channel) {
      channel.removeEventListener("message", onMessage)
      try { channel.close() } catch { /* ignore */ }
    }
  }
}

/** The connection failed before a complete response arrived. */
export function isNetworkError(err: unknown): boolean {
  return Boolean((err as { network?: boolean }).network)
}

function networkFailure(path: string, cause: unknown) {
  console.warn(`Network failure calling ${path}`, cause)
  window.dispatchEvent(new Event("kamra:offline"))
  return Object.assign(
    new Error(translate("Can't reach {product} right now. Check your connection - we'll reconnect automatically.")),
    { network: true },
  )
}

type FetchOptions = RequestInit & { allowRetry?: boolean }

async function doFetch(path: string, init?: FetchOptions, retried = false): Promise<any> { // eslint-disable-line @typescript-eslint/no-explicit-any -- whatever the method returns
  const { allowRetry = true, ...requestInit } = init ?? {}
  const token = csrfToken()
  const request = () =>
    fetch(path, {
      ...requestInit,
      headers: {
        "Content-Type": "application/json",
        ...(token ? { "X-Frappe-CSRF-Token": token } : {}),
        ...(init?.headers as Record<string, string> | undefined),
      },
      credentials: "include",
    })
  let res: Response
  try {
    res = await request()
  } catch (firstError) {
    // A lost response can hide a successful write that consumed a proof.
    if (!allowRetry) throw networkFailure(path, firstError)
    await new Promise((r) => setTimeout(r, 800))
    try {
      res = await request()
    } catch (err) {
      throw networkFailure(path, err)
    }
  }
  window.dispatchEvent(new Event("kamra:online"))
  if (!res.ok) {
    const body = await res.text()
    // a stale CSRF token (a sign-in in another tab): take the current one
    // and send it again once; no session left means sign in again
    if (allowRetry && !retried && isCsrfError(res.status, body)) {
      if (await refreshCsrfToken()) return doFetch(path, init, true)
      window.dispatchEvent(new Event("kamra:auth-error"))
    }
    // A 401/403 on anything other than the auth endpoints means the session may
    // be gone. Signal the auth layer to re-check (and redirect to /login if so)
    // instead of leaving a dead screen. Login's own 401 (wrong password) is
    // excluded so it doesn't trigger a session re-check.
    if (
      (res.status === 401 || res.status === 403) &&
      !path.includes("/api/method/login") &&
      !path.includes("/api/method/logout") &&
      !path.includes("user.reset_password") &&
      !path.includes("user.update_password")
    ) {
      window.dispatchEvent(new Event("kamra:auth-error"))
    }
    throw httpError(res.status, body)
  }
  try {
    return await res.json()
  } catch (err) {
    // Fetch can resolve the headers before the connection drops mid-body.
    if (err instanceof TypeError) throw networkFailure(path, err)
    throw err
  }
}

/** An HTTP failure whose message is already safe to show (see serverError);
 *  status, raw body, and structured day_close_refusal ride along for callers
 *  that branch on them. */
function httpError(status: number, body: string): Error {
  let day_close_refusal: unknown
  try {
    const parsed = body ? (JSON.parse(body) as { day_close_refusal?: unknown }) : null
    if (parsed && typeof parsed.day_close_refusal === "object" && parsed.day_close_refusal !== null) {
      day_close_refusal = parsed.day_close_refusal
    }
  } catch {
    /* non-JSON body */
  }
  const err = Object.assign(
    new Error(),
    { status, body, ...(day_close_refusal ? { day_close_refusal } : {}) },
  )
  err.message = serverError(err)
  if (status >= 500) console.warn(`Server error ${status}`, body.slice(0, 2000))
  return err
}

/** Turn any API failure into one short sentence for a person. Messages from
 *  frappe.throw are written for users and pass through; tracebacks, Python
 *  exception names and raw status lines never do. */
export function serverError(e: unknown): string {
  const { status, body, network, day_close_refusal } = e as {
    status?: number
    body?: string
    network?: boolean
    day_close_refusal?: { message?: unknown }
  }
  if (network) return translate((e as Error).message)
  let parsed: {
    exc_type?: string
    exception?: string
    _server_messages?: string
    day_close_refusal?: { message?: unknown }
  } = {}
  try {
    parsed = body ? JSON.parse(body) : {}
  } catch {
    /* not JSON (proxy error page) */
  }
  if (status === 401 || parsed.exc_type === "SessionExpired")
    return translate("Your session ended. Please sign in again.")
  // 5xx is an unhandled crash (frappe.throw answers 4xx): the text is internals
  if (!status || status < 500) {
    let firstNonInfo = ""
    let coded = ""
    let alertFallback = ""
    let flagged = ""
    let raising = ""
    const unsafe = /Traceback|File ".*", line \d+/
    const infoIndicators = new Set(["green", "blue", "cyan", "light-blue"])
    const successMsg = /^Successfully\b/i
    const codedRefusal = /(?:\[(?:HSP|KMR)-[A-Z0-9-]+\]|\b(?:HSP|KMR)-[A-Z0-9-]+:)/
    try {
      const entries = JSON.parse(parsed._server_messages ?? "[]")
      if (Array.isArray(entries)) {
        for (const entry of entries) {
          try {
            const raw = typeof entry === "string" ? JSON.parse(entry) : entry
            const msg = typeof raw === "string" ? { message: raw } : raw
            const message = msg?.message
            if (typeof message !== "string" && !Array.isArray(message)) continue
            const text = Array.isArray(message)
              ? message.map(item => htmlToText(String(item)).trim()).filter(Boolean).join("; ")
              : htmlToText(message).trim()
            if (!text || unsafe.test(text)) continue
            if (msg.raise_exception) raising = text
            if (msg.alert) {
              alertFallback ||= text
              continue
            }
            const indicator = String(msg.indicator ?? "").toLowerCase()
            if (indicator === "red" || indicator === "error") {
              flagged = text
              firstNonInfo ||= text
              continue
            }
            const isCoded = codedRefusal.test(text)
            const isInfo =
              !msg.raise_exception &&
              !isCoded &&
              (infoIndicators.has(indicator) || successMsg.test(text))
            if (isCoded) coded = text
            if (!isInfo) firstNonInfo ||= text
          } catch {
            // A malformed entry can precede a valid refusal.
          }
        }
      }
    } catch {
      /* fall through to the exception or HTTP status */
    }
    if (raising || flagged) return translate(raising || flagged)
    const exception = String(parsed.exception ?? "").trim()
    if (firstNonInfo && (parsed.exc_type === "MandatoryError" || exception.startsWith("frappe.exceptions.MandatoryError:")))
      return translate(firstNonInfo)
    if (coded) return translate(coded)
    const exc = htmlToText(exception.replace(/^[\w.]*(?:Error|Exception)(?::\s*|$)/, "")).trim()
    if (exc && !/^[\w.]+$/.test(exc) && !unsafe.test(exc)) return translate(exc)
    if (!exc && firstNonInfo) return translate(firstNonInfo)
    if (!exception && !parsed.exc_type && alertFallback) return translate(alertFallback)
    const refusalMsg = parsed.day_close_refusal?.message ?? day_close_refusal?.message
    if (typeof refusalMsg === "string") {
      const cleaned = htmlToText(refusalMsg).trim()
      if (cleaned && !unsafe.test(cleaned)) return translate(cleaned)
    }
  }
  if (status === 403)
    return translate("You don't have permission for that, or your session ended - sign in again if this persists.")
  if (status === 404) return translate("That record wasn't found - it may have been removed.")
  if (status === 429) return translate("Too many requests - give it a few seconds and try again.")
  if (status && status >= 500)
    return translate("Something went wrong on the server. Try again in a moment.")
  if (status) return translate("That didn't go through. Please try again.")
  console.warn("Unexpected error", e)
  return translate("Something unexpected went wrong. Try again - if it keeps happening, let your admin know.")
}

export async function login(usr: string, pwd: string) {
  await doFetch("/api/method/login", {
    method: "POST",
    body: JSON.stringify({ usr, pwd }),
  })
  clearCurrentProperty()
  announceSessionChange("login")
}

export async function logout(options?: { onConfirmed?: () => void }) {
  try {
    await doFetch("/api/method/logout", { method: "POST" })
  } catch (err) {
    // HTTP 401 means the server session has already expired/ended; complete
    // local cleanup and redirect rather than trapping the user in authed state.
    if ((err as { status?: number })?.status !== 401) throw err
  }
  clearCurrentProperty()
  ;(window as unknown as { csrf_token?: string }).csrf_token = undefined
  try { sessionStorage.removeItem("kamra:app") } catch { /* ignore */ }
  options?.onConfirmed?.()
  announceSessionChange("logout")
  window.location.assign(LOGOUT_REDIRECT_URL)
  return true
}

/** Ask Frappe to email a reset link. Same reply whether the account exists. */
export async function requestPasswordReset(user: string) {
  await doFetch("/api/method/frappe.core.doctype.user.user.reset_password", {
    method: "POST",
    body: JSON.stringify({ user }),
  })
}

/** Set a new password from a reset email key, or change it while signed in
 *  (pass the current password). Frappe signs the user in on success. */
export async function updatePassword(opts: {
  new_password: string
  key?: string
  old_password?: string
  logout_all_sessions?: boolean
}) {
  await doFetch("/api/method/frappe.core.doctype.user.user.update_password", {
    method: "POST",
    body: JSON.stringify({
      new_password: opts.new_password,
      key: opts.key || undefined,
      old_password: opts.old_password || undefined,
      logout_all_sessions: opts.logout_all_sessions ? 1 : 0,
    }),
  })
  announceSessionChange()
}

/** A raw POST (a multipart upload, or a stream read as it arrives) that
 *  refreshes a stale CSRF token once, like doFetch. A JSON body is sent as
 *  JSON; a FormData body lets the browser set the multipart boundary. */
export async function postRaw(url: string, body: FormData | object): Promise<Response> {
  const form = body instanceof FormData
  const send = () => {
    const token = csrfToken()
    return fetch(url, {
      method: "POST",
      headers: {
        ...(form ? {} : { "Content-Type": "application/json" }),
        ...(token ? { "X-Frappe-CSRF-Token": token } : {}),
      },
      body: form ? body : JSON.stringify(body),
      credentials: "include",
    })
  }
  const res = await send()
  if (res.status !== 400) return res
  const text = await res.clone().text()
  return isCsrfError(res.status, text) && await refreshCsrfToken() ? send() : res
}

/** Upload an image to Frappe's public files; resolves to its served URL.
 *  Pass doctype/docname/fieldname so Attach Image fields keep a real File
 *  link - otherwise the URL shows in the form but is easy to lose on save. */
export async function uploadFile(
  file: File,
  opts?: { doctype?: string; docname?: string; fieldname?: string },
): Promise<string> {
  const fd = new FormData()
  fd.append("file", file, file.name)
  fd.append("is_private", "0")
  if (opts?.doctype) fd.append("doctype", opts.doctype)
  if (opts?.docname) fd.append("docname", opts.docname)
  if (opts?.fieldname) fd.append("fieldname", opts.fieldname)
  const res = await postRaw("/api/method/upload_file", fd)
  if (!res.ok) throw httpError(res.status, await res.text())
  const out = (await res.json()) as { message?: { file_url?: string } }
  const url = out.message?.file_url
  if (!url) throw new Error("upload returned no file URL")
  return url
}

/** Upload a file to a custom Kamra endpoint (multipart), returning its result.
 *  Unlike uploadFile (Frappe's built-in upload_file, which authorises against
 *  the target doctype's own perms), this posts to a @require_roles endpoint that
 *  handles the File itself - the pattern the rest of Kamra uses. */
export async function uploadTo(
  method: string,
  file: File,
  fields: Record<string, string> = {},
): Promise<{ file_url: string; file_name: string }> {
  const fd = new FormData()
  fd.append("file", file, file.name)
  for (const [k, v] of Object.entries(fields)) fd.append(k, v)
  const res = await postRaw(`/api/method/${method}`, fd)
  if (!res.ok) throw httpError(res.status, await res.text())
  const out = (await res.json()) as {
    message?: { file_url?: string; file_name?: string }
  }
  if (!out.message?.file_url) throw new Error("upload returned no file URL")
  return out.message as { file_url: string; file_name: string }
}

export async function frappeFetch<T = unknown>(
  path: string,
  init?: FetchOptions,
): Promise<T> {
  return (await doFetch(path, init)) as T
}

/** A fresh idempotency key: one per money action, reused on its retries. */
export function newIdempotencyKey(): string {
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `k-${Date.now()}-${Math.random().toString(36).slice(2)}`
}

export async function call<T = unknown>(
  method: string,
  params: Record<string, unknown> = {},
): Promise<T> {
  if (method === "kamra.payment_display.payment_display" || method === "kamra.stay_position.get_stay_position") {
    const query = new URLSearchParams(Object.entries(params).map(([key, value]) => [key, String(value)]))
    const result = await frappeFetch<{ message: T }>(`/api/method/${method}?${query}`, { method: "GET" })
    return result.message
  }
  // These endpoints use names that Frappe masks before request hooks run.
  if (method === "kamra.api.set_cashier_pin") {
    params = {
      pin_secret: params.pin_secret ?? params.pin,
      ...(params.current_password ? { current_password: params.current_password } : {}),
    }
  } else if (method === "kamra.api.verify_cashier_pin") {
    params = { property: params.property, pin_secret: params.pin_secret ?? params.pin }
  } else if (method === "kamra.api.set_agreed_rate") {
    const { pin, supervisor_pin, pin_secret, ...fields } = params
    params = { ...fields, pin_secret: pin_secret ?? pin ?? supervisor_pin }
  } else if (method === "kamra.api.post_discount" || method === "kamra.api.decide_allowance" || method === "kamra.api.request_folio_refund"
    || method === "kamra.api.request_security_deposit_refund" || method === "kamra.api.pay_out_folio_refund" || method === "kamra.api.correct_folio_payment") {
    const { pin, supervisor_pin, pin_secret, confirm_pin_secret, ...fields } = params
    params = { ...fields, pin_secret: pin_secret ?? pin }
    if (method === "kamra.api.decide_allowance" || method === "kamra.api.correct_folio_payment") params.confirm_pin_secret = confirm_pin_secret ?? supervisor_pin
  } else if (["kamra.api.booking_quotation", "kamra.api.email_booking_quotation", "kamra.api.group_cancel"].includes(method)) {
    // Match server-localized quotations and cancellation notices to the desk language.
    params = { ...params, _lang: getLang() }
  }
  if (method === "kamra.api.check_in") {
    const { supervisor_pin, pin_secret, dirty_room_supervisor_pin, dirty_room_pin_secret, ...fields } = params
    const waiverPin = pin_secret ?? supervisor_pin
    const dirtyPin = dirty_room_pin_secret ?? dirty_room_supervisor_pin
    params = {
      ...fields,
      ...(waiverPin !== undefined ? { pin_secret: waiverPin } : {}),
      ...(dirtyPin !== undefined ? { dirty_room_pin_secret: dirtyPin } : {}),
    }
  } else if (method === "kamra.packages.reconcile_package_allowances" || method === "kamra.api.move_reservation" || method === "kamra.api.move_room" || method === "kamra.api.approve_folio_refund") {
    const { supervisor_pin, pin_secret, ...fields } = params
    params = { ...fields, pin_secret: pin_secret ?? supervisor_pin }
  }
  const data = await frappeFetch<{ message: T }>(`/api/method/${method}`, {
    method: "POST",
    allowRetry: method !== "kamra.receipts.email_billing_documents" && method !== "kamra.checkin.key_operation" && (method !== "kamra.api.set_cashier_pin" || Boolean(params.current_password)),
    body: JSON.stringify(params),
  })
  return data.message
}

/** Return fields from the native invoice cancellation and credit note endpoints. */
export interface InvoiceCorrectionResult {
  cancelled?: string | null
  credit_note?: string | null
  number?: string | null
  rebill?: string | null
  sales_invoice?: string | null
  draft?: boolean | number | null
  status?: string | null
  message?: string | null
}

/** Call an allow_guest endpoint as a guest, whoever is logged in.
 *  Public pages (booking, listings) must not ride the staff session: a CSRF
 *  token captured at page load goes stale the moment someone logs in or out
 *  in another tab, and Frappe then rejects every POST with a 400. Without
 *  the cookie there is no session, so no CSRF check and no auth redirect. */
export async function callGuest<T = unknown>(
  method: string,
  params: Record<string, unknown> = {},
): Promise<T> {
  const path = `/api/method/${method}`
  let res: Response
  try {
    // no auto-retry here: guest calls include book/pay, which must not repeat
    res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(params),
      credentials: "omit",
    })
  } catch (err) {
    console.warn(`Network failure calling ${path}`, err)
    window.dispatchEvent(new Event("kamra:offline"))
    throw Object.assign(
      new Error("You seem to be offline. Check your connection and try again."),
      { network: true },
    )
  }
  window.dispatchEvent(new Event("kamra:online"))
  if (!res.ok) throw httpError(res.status, await res.text())
  return ((await res.json()) as { message: T }).message
}

export interface WhoAmI {
  user: string
  full_name: string
  roles: string[]
  can_manage_approval_pin?: boolean
  proforma_delivery_only?: boolean
}

export const whoami = () => call<WhoAmI>("kamra.api.whoami")

/** Which parts of Kamra this property runs. Empty on the server means
 *  "all of them", so an existing property is untouched. */
export function enabledModules() {
  const property = getCurrentProperty({ confirmedOnly: true })
  return property ? call<string[]>("kamra.api.enabled_modules", { property }) : Promise.resolve(undefined)
}

export interface ReservationRow {
  room_number: string | null
  name: string
  guest_name: string
  room_type: string
  room: string | null
  status: string
  source: string
  check_in_date: string
  check_out_date: string
  nights: number
  adults: number
  children: number
  special_requests: string | null
  channel: string | null
  precheckin_status: "Not Started" | "Submitted" | "Verified" | null
  pre_checked_in?: boolean
  eta: string | null
  precheckin_token: string | null
  booked_by_name: string | null
  booked_by_phone: string | null
  booker_relation: string | null
  contact_preference: "Guest" | "Booker" | "Both" | null
  company: string | null
  paid_total: number
  balance_warning?: string | null
  balance_due: number | null
}

export interface RoomRow {
  name: string
  room_number: string
  room_type: string
  floor: string | null
  housekeeping_status:
    | "Clean"
    | "Dirty"
    | "Pickup"
    | "Inspected"
    | "Ready"
    | "Out of Service"
    | "Out of Order"
  occupancy_status: "Vacant" | "Occupied"
}

export interface Snapshot {
  date: string
  business_date?: string | null
  arrivals: ReservationRow[]
  departures_due: ReservationRow[]
  departures_overdue: ReservationRow[]
  checked_out: ReservationRow[]
  departures: ReservationRow[]
  in_house: ReservationRow[]
  rooms: RoomRow[]
  minutes_saved_30d: number
}

export interface CalendarCell {
  date: string
  available: number
  rate: number | null
  rate_label?: string | null
}

export interface CalendarRow {
  room_type: string
  room_type_name: string
  total_rooms: number
  rate_plan?: string | null
  rate_plan_label?: string | null
  cells: CalendarCell[]
}

export interface CalendarData {
  start: string
  days: number
  dates: string[]
  rate_plan?: string | null
  rate_plan_label?: string | null
  currency?: string | null
  room_types: CalendarRow[]
}

export interface BookingOptions {
  hold_minutes?: number
  hold_max_minutes?: number
  room_types: {
    name: string
    room_type_name: string
    base_price: number
    adults_capacity: number
    children_capacity: number
    max_extra_beds?: number
  }[]
  meal_plans: {
    name: string
    code: string
    label: string
    price_per_adult: number
    is_default: 0 | 1
  }[]
  default_plan_by_stay_type?: { overnight: string | null; day_use: string | null }
  rate_plans: {
    meal_plan_policy?: "Guest Choice" | "Fixed Meal Plan" | "Room Only" | null
    default_meal_plan?: string | null
    stay_type?: string
    billing_basis?: string
    name: string
    rate_plan_name: string
    code: string
    is_default?: 0 | 1
    rate_category?: string | null
    /** OPERA Rate Code "Discount": 0 = the desk can't discount this plan */
    discount_eligible?: 0 | 1
    /** Rate plan currency when selling foreign tariffs (e.g. USD, KWD) */
    currency?: string | null
  }[]
  default_plan?: string | null
  default_rate_plan?: string | null
  rate_plan_required?: boolean
  all_active_plans_tariff?: boolean
  /** may give a reservation / walk-in discount at all */
  can_discount?: boolean
  /** the front desk's discount limit, % (above it a supervisor signs off) */
  rate_override_limit_pct?: number
  /** active Rate Change / Adjust reason codes a discount can carry */
  discount_reasons?: DiscountReason[]
  companies: {
    name: string
    company_name: string
    negotiated_rate_plan?: string | null
  }[]
  travel_agents: { name: string; agent_name: string; commission_pct: number; negotiated_rate_plan?: string | null }[]
  ota_channels?: string[]
  /** each OTA's default commission % (its Travel Agent record of type OTA) */
  ota_commission?: Record<string, number>
  /** may type a night's price (Revenue Manager / Hotel Admin) */
  can_set_rate?: boolean
  checkin_room_readiness?: "Warn only" | "Require ready"
  requires_inspection?: boolean | 0 | 1
  room_readiness_supervisors?: { user: string; full_name: string }[]
  experiences: {
    name: string
    experience_name: string
    category: string | null
    price: number
    gst_rate: number
  }[]
  property: {
    business_date?: string
    local_datetime?: string
    sell_message: string | null
    free_cancel_days: number
    cancellation_fee: "None" | "First Night" | "Full Stay"
    no_show_charge: "None" | "First Night" | "Full Stay"
    deposit_pct: number
    country: string
    pets_allowed: 0 | 1
    pet_charge: number
    pet_charge_basis: "Per stay" | "Per night"
    checkin_room_readiness?: "Warn only" | "Require ready"
    requires_inspection?: 0 | 1
    /** the property's standard times, HH:MM */
    checkin_time: string
    checkout_time: string
  }
}

/** One night of a contract stay over a season or tariff change (OPERA Rate Changes During Stay):
 *  its own tariff amount and the home-currency rate it locks. */
export interface ContractTariffNight {
  date: string
  nightly: number
  agreed_rate: number
  item_price?: string | null
}

export interface ContractTariff {
  currency: string
  nightly: number
  property_currency: string
  fx_rate: number
  fx_date: string
  /** each night's own tariff, when the stay crosses a tariff change; the figures above are the check-in night's */
  nights?: ContractTariffNight[]
  /** a derived plan's base plan, whose contract it prices from */
  derived_from?: string
}

export interface ContractSummary {
  currency: string
  fx_rate: number
  fx_date: string | null
  fx_lock_policy?: string | null
  room_base_total: number
  room_discount_total: number
  room_net_total: number
  room_tax_included: boolean
  room_tax_amount: number
  room_after_tax_total: number
  has_home_currency_extras: boolean
  home_extras_total: number
  extras_home_total?: number
}

export interface AgreedTerms {
  currency: string
  amount: number
  basis?: "gross" | "net" | null
  home_amount?: number | null
  published_home?: number | null
  fx_rate?: number | null
  fx_date?: string | null
  fx_source?: string | null
  reason_code?: string | null
  note?: string | null
  set_by?: string | null
  set_at?: string | null
}

export interface TariffReference {
  pricing_basis?: "fixed_home" | "fixed_foreign"
  fixed_rate_amount?: number
  tariff?: ContractTariff | null
  agreed_rate?: number | null
  desk_agreed?: AgreedTerms | null
  agreed_override?: AgreedTerms | null
  agreed_currency?: string | null
  agreed_amount?: number | null
  agreed_basis?: "gross" | "net" | null
  agreed_fx_rate?: number | null
  agreed_fx_date?: string | null
}

/** A bill's contract currency beside its home amounts (kamra.folio.reference_currency): Property
 *  reference_currency_calculation ACTUAL - the rate the stay was priced or its nights posted at - or
 *  CURRENT - today's published rate - with the bill's total and balance in that currency. */
export interface ReferenceCurrency {
  currency: string
  home_currency: string
  calculation: "ACTUAL" | "CURRENT"
  fx_rate: number
  fx_date: string | null
  /** an ACTUAL Current Date stay: how many posted nights the average rate is of */
  posted_nights?: number
  grand_total_reference?: number
  balance_reference?: number
}

export interface TaxBasis {
  label: string
  rate: number
  inclusive: boolean | 0 | 1
  determined?: boolean | 0 | 1
  template?: string | null
}

export const TAX_NOT_SET_UP_MSG =
  "Sales tax isn't set up for this hotel's company. Finance sets it in Accounting."

/** PR-11: true only when the tax bridge explicitly returned determined === 0.
 *  Older bridges omit `determined`, which stays quiet. */
export function isTaxUndetermined(basis?: TaxBasis | null): boolean {
  return basis != null && basis.determined !== undefined && !Number(basis.determined)
}

export interface QuoteDisplays {
  tax_display?: { text: string } | null
  levy_display?: { label: string; amount: number } | null
}

export interface Quote extends TariffReference, QuoteDisplays {
  room_levy_inclusive?: number
  room_levy_label?: string
  room_levy?: number
  restriction?: { allowed: boolean; summary: string; violations: { code: string; message: string }[] }
  nights: number
  /** same-day stay: nights is 0 and one date is billed */
  day_use?: boolean
  property_currency?: string
  rate_currency?: string
  discount_currency?: string | null
  contract_summary?: ContractSummary | null
  nightly: {
    date: string
    /** the night's net room rate (after the desk's discount), before tax */
    rate: number
    hand_set?: boolean
    gst_rate?: number
    /** the night's room rate before the desk's discount, before tax */
    base_rate?: number
    discount_type?: "Percent" | "Amount" | null
    discount_value?: number
    discount_currency?: string | null
    discount_amount?: number
    contract_currency?: string
    contract_base_rate?: number
    contract_discount_amount?: number
    contract_rate?: number
    fixed_rate?: 0 | 1
  }[]
  /** net accommodation, after the desk's discount */
  room_total: number
  /** accommodation before the desk's discount, on the basis the desk
   * entered it (gross where rates include tax) */
  room_base_total?: number
  /** the desk's discount on that same basis; already inside room_total */
  reservation_discount_total?: number
  /** the voucher's part of `discount` */
  voucher_discount?: number
  /** what the desk's discount takes to book (kamra.api.discount_governance) */
  discount_governance?: DiscountGovernance
  /** a Complimentary or House Use plan: who signs the booking off
   * (kamra.api.comp_rate_governance) */
  comp_governance?: CompGovernance
  line_items?: { component: string; is_tax_inclusive?: boolean }[]
  meal_total: number
  /** the rate plan the price is on - picked, or the company's negotiated one */
  rate_plan?: string | null
  /** guests above the room's capacity, at the price agreed on the booking */
  over_capacity_total?: number
  pet_charge?: number
  discount: number
  /** long-stay discount already taken off room_total */
  long_stay?: { rule: string; min_nights: number; percent: number; amount: number } | null
  /** advance the stay's dates ask for: a season's %, else the property's */
  advance?: { percent: number; season: string | null; amount: number }
  amount_before_tax: number
  tax_percent: number
  tax_amount: number
  tax_basis?: TaxBasis | null
  amount_after_tax: number
  /** what cancelling would cost, judged from today by the same rules as
   * cancellation_preview - free_until is never in the past */
  cancellation?: CancellationOutlook
}

export interface CancellationOutlook {
  free_now: boolean
  /** last free date; null while free_now means free up to arrival */
  free_until: string | null
  fee_basis: string
  /** "the first night", "50% of the stay" */
  fee_label: string
  non_refundable_season: string | null
}

export const DEMO_PROPERTY = "Kamra Demo Palace"

// Every Kamra site hosts exactly one Property. The public booking engine
// (/book) has no logged-in session to read a chosen property from, so it
// asks the site which one to show instead of assuming the demo property.
export const getDefaultProperty = () =>
  callGuest<string>("kamra.public_api.default_property")

// Active property - set by the header switcher, read at call time.
let currentProperty =
  safeGetStorage(PROPERTY_KEY) ||
  (whiteLabel() ? "" : DEMO_PROPERTY)

// A stored selection (or demo default) is only a hint until hydration.
let confirmedProperty = ""
let currentPropertyUser = safeGetStorage(PROPERTY_USER_KEY) || ""

export function getCurrentProperty(options?: { confirmedOnly: boolean }) {
  return options?.confirmedOnly && currentProperty !== confirmedProperty ? "" : currentProperty
}

export function clearCurrentProperty() {
  confirmedProperty = ""
  currentProperty = ""
  currentPropertyUser = ""
  safeRemoveStorage(PROPERTY_KEY)
  safeRemoveStorage(PROPERTY_USER_KEY)
}

export function setCurrentProperty(p: string, options?: { confirmed?: boolean; user?: string }) {
  if (options?.user !== undefined) currentPropertyUser = options.user
  if (options?.confirmed) confirmedProperty = p.trim() ? p : ""
  else if (p !== currentProperty) confirmedProperty = ""
  currentProperty = p
  if (p) safeSetStorage(PROPERTY_KEY, p)
  else safeRemoveStorage(PROPERTY_KEY)
  if (currentPropertyUser) safeSetStorage(PROPERTY_USER_KEY, currentPropertyUser)
}

/** Bind stored kamra_property to the active authenticated user.
 *  Returns true when an unconfirmed/unowned stored property still needs
 *  validation against kamra.api.my_properties. */
export function bindPropertyUser(user: string | null): boolean {
  if (!user || user === "Guest") {
    clearCurrentProperty()
    return false
  }
  const storedProperty = safeGetStorage(PROPERTY_KEY) || ""
  const storedOwner = safeGetStorage(PROPERTY_USER_KEY) || ""
  const owner = storedOwner || currentPropertyUser
  if (owner && owner !== user) {
    clearCurrentProperty()
    currentPropertyUser = user
    safeSetStorage(PROPERTY_USER_KEY, user)
    announceSessionChange("login")
    return false
  }
  if (!storedProperty) {
    if (
      (currentPropertyUser && currentPropertyUser !== user) ||
      (currentProperty && currentProperty !== (whiteLabel() ? "" : DEMO_PROPERTY))
    ) {
      currentProperty = ""
    }
    confirmedProperty = ""
    currentPropertyUser = user
    safeSetStorage(PROPERTY_USER_KEY, user)
    return false
  }
  if (!owner) {
    confirmedProperty = ""
    currentProperty = storedProperty
    currentPropertyUser = user
    return true
  }
  currentPropertyUser = user
  if (currentProperty !== storedProperty) {
    currentProperty = storedProperty
    confirmedProperty = ""
  }
  return confirmedProperty !== currentProperty
}

export function validateCurrentProperty(properties: Pick<PropertyRow, "name">[], user?: string): string {
  if (user) currentPropertyUser = user
  if (properties.length === 0) {
    confirmedProperty = ""
    currentProperty = ""
    safeRemoveStorage(PROPERTY_KEY)
    if (currentPropertyUser) safeSetStorage(PROPERTY_USER_KEY, currentPropertyUser)
    return ""
  }
  const candidate = currentProperty || safeGetStorage(PROPERTY_KEY) || ""
  const valid = properties.find(p => p.name === candidate)
  const selected = (valid ?? properties[0]).name
  setCurrentProperty(selected, { confirmed: true, user: currentPropertyUser || user })
  return selected
}

export interface PropertyRow {
  business_date: string
  calendar_date: string
  name: string
  property_name: string
  city: string | null
}

export const myProperties = () =>
  call<PropertyRow[]>("kamra.api.my_properties")

export const getSnapshot = (date?: string) =>
  call<Snapshot>("kamra.api.front_desk_snapshot", {
    property: getCurrentProperty(),
    ...(date ? { date } : {}),
  })

export const getCalendar = (days = 14, startDate?: string) =>
  call<CalendarData>("kamra.api.availability_calendar", {
    property: getCurrentProperty(),
    days,
    start_date: startDate ?? null,
  })

export const getBookingOptions = () =>
  call<BookingOptions>("kamra.api.booking_options", {
    property: getCurrentProperty(),
  })

export interface QuoteParams {
  room_type: string
  check_in_date: string
  check_out_date: string
  adults: number
  children: number
  meal_plan?: string
  /** blank: the company's negotiated plan applies (server-side) */
  rate_plan?: string
  /** the Corporate Account the stay is for - prices on its negotiated plan */
  company?: string
  voucher_code?: string
  over_capacity_charge?: number
  pets?: number
  extra_beds?: number
  check_in_time?: string
  check_out_time?: string
  /** nights the desk priced by hand; the rest are priced by Kamra */
  night_prices?: NightPrice[]
  /** the desk's discount (DiscountArgs) and, above the limit, the sign-off */
  discount_type?: "Percent" | "Amount"
  discount_value?: number
  discount_currency?: string
  discount_reason?: string
  night_discounts?: DiscountArgs["night_discounts"]
  /** a manager's fixed-rate override of a plan that takes no discount */
  fixed_rate?: 0 | 1
  supervisor_user?: string
  supervisor_pin?: string
}

export const getQuote = (params: QuoteParams) =>
  call<Quote>("kamra.api.get_quote", { property: getCurrentProperty(), ...params })

export interface GuestHit {
  name: string
  full_name: string
  phone: string | null
  email: string | null
  vip: 0 | 1
  blacklisted: 0 | 1
  blacklist_reason?: string | null
  stays: number
  last_stay: string | null
}

export const guestSearch = (q: string) =>
  call<GuestHit[]>("kamra.api.guest_search", { q })

/** Server-side blacklist check for the guest a booking would attach to:
 *  the picked profile, else the profile matching this phone. */
export interface GuestAlert {
  guest: string | null
  full_name?: string | null
  blacklisted: 0 | 1
  blacklist_reason: string | null
  can_override?: 0 | 1
}

export const guestAlert = (params: { guest?: string; phone?: string }) =>
  call<GuestAlert>("kamra.api.guest_alert", params)

export const setGuestBlacklist = (guest: string, blacklisted: boolean, reason: string) =>
  call<{ guest: string; blacklisted: 0 | 1; blacklist_reason: string | null }>(
    "kamra.api.set_guest_blacklist",
    { guest, blacklisted: blacklisted ? 1 : 0, reason },
  )

export const createBooking = (
  params: QuoteParams & {
    guest_name: string
    phone?: string
    guest?: string
    room?: string
    company?: string
    travel_agent?: string
    booking_type?: string
    booked_by_name?: string
    booked_by_phone?: string
    booker_relation?: string
    contact_preference?: string
    waitlist?: number
    over_capacity_reason?: string
    over_capacity_guests?: number
    over_capacity_charge?: number
    addons?: { experience: string; qty: number }[]
    guest_category?: string
    stay_details?: Record<string, unknown>
    instructions?: { department: string; instruction: string }[]
    /** HH:MM - a day-use slot, or the ETA / ETD of an overnight stay */
    check_in_time?: string
    check_out_time?: string
    blacklist_override_reason?: string
    /** Finance / Hotel Admin only: book past a company credit block (logged) */
    credit_override_reason?: string
    booked_via?: string
    ota_ref?: string
    ota_total?: number
    ota_commission_pct?: number
    marketing_consent?: number
    market_segment?: string
  },
) =>
  call<{
    reservation: string
    room: string | null
    room_number: string | null
    amount_after_tax: number
    status?: string
    credit_warning?: { company: string; reasons: string[]; overridden: boolean }
  }>("kamra.api.create_booking", { property: getCurrentProperty(), ...params })

/** Request to Book: confirm the stay and take a room (refused, with the
 * reason, when the dates sold out meanwhile). */
export const acceptBookingRequest = (reservation: string, room?: string) =>
  call<{ reservation: string; status: string; room: string | null; notified: string[] }>(
    "kamra.booking_requests.accept_booking_request",
    { reservation, ...(room ? { room } : {}) },
  )

/** Request to Book: decline with a reason (sent to the guest), no fee. */
export const declineBookingRequest = (reservation: string, reason: string) =>
  call<{ reservation: string; status: string; notified: string[]; note?: string }>(
    "kamra.booking_requests.decline_booking_request",
    { reservation, reason },
  )

export const promoteWaitlist = (reservation: string) =>
  call<{ ok: boolean; reservation: string; room: string }>(
    "kamra.api.promote_waitlist",
    { reservation },
  )

export const confirmPendingReservation = (reservation: string) =>
  call<{ reservation: string; status: string; deposit_state?: unknown }>(
    "kamra.api.confirm_pending_reservation",
    { reservation },
  )

export const extendHold = (reservation: string, hold_expires_on: string) =>
  call<{ reservation: string; status: string; hold_expires_on: string }>(
    "kamra.api.extend_hold",
    { reservation, hold_expires_on },
  )

// --- Banquets: the function business, enquiry → event order → bill ---

export type FunctionStatus =
  | "Enquiry"
  | "Tentative"
  | "Confirmed"
  | "Completed"
  | "Cancelled"
  | "Lost"

export interface BanquetMenuCourse {
  name?: string
  course: string
  dishes: string | null
  choice_of: number
  is_live_counter: 0 | 1
}
export interface BanquetMenu {
  name: string
  menu_name: string
  menu_code: string | null
  meal_period: string
  food_type: string
  service_style: string
  cuisine: string | null
  rate_per_pax: number
  min_pax: number
  gst_rate: number
  inclusions: string | null
  exclusions: string | null
  courses: BanquetMenuCourse[]
}
export interface BanquetService {
  name: string
  item_name: string
  category: string
  uom: string
  rate: number
  gst_rate: number
  chargeable: 0 | 1
  is_alcohol: 0 | 1
  on_pack_list: 0 | 1
  description: string | null
}
export interface BanquetVenue {
  name: string
  venue_name: string
  venue_code: string | null
  venue_type: string
  capacity: number
  min_capacity: number
  area_sqft: number
  base_price: number
  hourly_rate: number
  min_hours: number
  gst_rate: number
  setup_styles: string | null
  amenities: string | null
}
export interface BanquetCatalogue {
  menus: BanquetMenu[]
  services: BanquetService[]
  venues: BanquetVenue[]
}

export interface FunctionItem {
  name: string
  item_type: string
  item_name: string
  banquet_menu: string | null
  service_item: string | null
  description: string | null
  qty: number
  uom: string
  list_rate: number
  rate: number
  chargeable: 0 | 1
  is_alcohol: 0 | 1
  on_pack_list: 0 | 1
  tax_exempt: 0 | 1
  amount: number
  net_amount: number
  gst_rate: number
  gst_amount: number
  total: number
  notes: string | null
}
export interface PaymentTerm {
  name: string
  milestone: string
  due_date: string | null
  percent: number
  amount: number
  status: "Pending" | "Overdue" | "Received" | "Waived"
  received_on: string | null
  reference: string | null
}
export interface OpenItem {
  name: string
  title: string
  detail: string | null
  owner_side: "Hotel" | "Client"
  due_date: string | null
  price_impact: number
  status: "Open" | "Agreed" | "Dropped"
}
export interface QuoteRevision {
  name: string
  version: number
  revised_on: string
  revised_by: string
  grand_total: number
  pax: number
  change_note: string | null
}
export interface BanquetReceipt {
  name: string
  receipt_date: string
  kind: string
  mode: string
  amount: number
  reference: string | null
  folio_payment?: string | null
  native?: 0 | 1
}
export interface FunctionAlert {
  kind: string
  urgency: "high" | "normal"
  message: string
}
export interface FunctionSheet {
  name: string
  property: string
  currency?: string
  currency_symbol?: string
  locale?: string
  tax_label?: string
  venue: string
  event_type: string
  event_name: string | null
  status: FunctionStatus
  enquiry_date: string
  source: string
  sales_owner: string | null
  follow_up_date: string | null
  tentative_until: string | null
  lost_reason: string | null
  event_date: string
  end_date: string | null
  start_time: string | null
  end_time: string | null
  billable_hours: number
  session: string
  setup_style: string | null
  setup_notes: string | null
  setup_from: string | null
  teardown_by: string | null
  customer_name: string
  customer_phone: string | null
  customer_email: string | null
  customer_confirmed_on: string | null
  customer_confirm_channel: string | null
  customer_confirm_outcome: string | null
  customer_confirm_notes: string | null
  company: string | null
  travel_agent: string | null
  billing_name: string | null
  gstin: string | null
  billing_address: string | null
  place_of_supply: string | null
  attendees: number
  pax_guaranteed: number
  pax_actual: number
  billable_pax: number
  rate_basis: string
  green_room: string | null
  green_room_from: string | null
  green_room_to: string | null
  green_room_complimentary: 0 | 1
  green_room_block: string | null
  venue_rental_list: number
  venue_rental: number
  subtotal: number
  discount_amount: number
  service_charge_percent: number
  service_charge: number
  taxable_amount: number
  tax_amount: number
  grand_total: number
  non_chargeable_value: number
  advance_received: number
  balance_due: number
  food_cost: number
  service_cost: number
  total_cost: number
  input_tax_credit: number
  itc_eligible: 0 | 1
  net_cost: number
  gross_margin: number
  margin_percent: number
  customer: string | null
  refundable_deposit: number
  deposit_held: number
  deposit_refunded: number
  damage_amount: number
  damage_note: string | null
  closed_out_on: string | null
  closed_out_by: string | null
  quote_version: number
  quote_sent_on: string | null
  quote_emailed_on: string | null
  quote_valid_till: string | null
  beo_number: string | null
  beo_generated_on: string | null
  contract_signed_on: string | null
  payment_terms_note: string | null
  requirements: string | null
  beo_notes: string | null
  internal_notes: string | null
  group_booking: string | null
  folio: string | null
  posted_to_folio: 0 | 1
  /** 1 when the ERP accounting bridge issues the fiscal documents: money
   *  and the tax invoice run through a folio */
  fiscal_bridge?: 0 | 1
  /** the standalone function's own (stay-less) folio, once opened */
  event_folio?: string | null
  items: FunctionItem[]
  selections: {
    name: string
    banquet_menu: string
    course: string | null
    dish: string | null
    dish_name: string
    food_type: string | null
    kitchen: string | null
    supplement_per_pax: number
    cost_per_portion: number
    portion_per_pax: number
    note: string | null
  }[]
  payment_terms: PaymentTerm[]
  open_items: OpenItem[]
  revisions: QuoteRevision[]
  receipts: BanquetReceipt[]
  venue_detail: Partial<BanquetVenue>
  group_detail: {
    name: string
    group_name: string
    check_in_date?: string
    check_out_date?: string
    status?: string
  } | null
  scheduled_total: number
  open_item_impact: number
  next_actions: FunctionAlert[]
}

export interface BanquetCalendarCell {
  name: string
  venue: string
  event_type: string
  event_name: string | null
  status: FunctionStatus
  event_date: string
  end_date: string | null
  start_time: string
  end_time: string
  customer_name: string
  company: string | null
  pax: number
  grand_total: number
  advance_received: number
  balance_due: number
  setup_style: string | null
  day_index: number
  day_span: number
}
export interface BanquetCalendarData {
  start: string
  days: number
  dates: string[]
  venues: (BanquetVenue & {
    bookings: BanquetCalendarCell[]
    by_date: Record<string, BanquetCalendarCell[]>
  })[]
}

export interface AvailabilityVenue extends BanquetVenue {
  available: boolean
  fits: boolean
  under_minimum: boolean
  conflicts: {
    name: string
    customer_name: string
    event_date: string
    start_time: string | null
    end_time: string | null
    status: string
    kind: "confirmed" | "tentative"
  }[]
}

export interface PipelineBucket {
  key: string
  count: number
  value: number
  pax: number
}
export interface PipelineMonth {
  month: string
  count: number
  pax: number
  confirmed_value: number
  pipeline_value: number
  lost_value: number
  received: number
  outstanding: number
  statuses: Record<string, { count: number; value: number; pax: number }>
}
export interface BanquetPipeline {
  from: string
  to: string
  months: PipelineMonth[]
  by_status: PipelineBucket[]
  by_event_type: PipelineBucket[]
  by_venue: PipelineBucket[]
  by_source: PipelineBucket[]
  totals: {
    functions: number
    confirmed_value: number
    pipeline_value: number
    outstanding: number
    conversion_rate: number | null
  }
  lost_reasons: { reason: string; count: number }[]
}

export interface ReminderRow {
  function: string
  customer_name: string
  venue: string
  event_date: string
  status: FunctionStatus
  grand_total: number
  balance_due: number
  sales_owner: string | null
  alerts: FunctionAlert[]
}

export type DocumentKind = "quote" | "contract" | "beo" | "pack_list" | "invoice"
export interface BanquetDocument {
  header: {
    kind: DocumentKind
    title: string
    number: string
    is_final: boolean
    function: string
    reference: string
    issued_on: string | null
    version: number
    printed_on: string
    valid_till: string | null
    beo_number: string | null
    amount_in_words: string
    service_code_label: string
    footer: string | null
    invoice_footer?: string | null
    place_of_supply: string | null
    tax_label: string
    tax_id_label: string
  }
  property: Record<string, string | null>
  customer: Record<string, string | null>
  event: Record<string, string | number | boolean | null>
  totals: {
    subtotal: number
    discount: number
    taxable: number
    tax: number
    grand_total: number
    complimentary_value: number
    received: number
    balance_due: number
    tax_summary: { gst_rate: number; taxable: number; tax: number }[]
  }
  lines: (FunctionItem & { service_code: string | null })[]
  complimentary: (FunctionItem & { service_code: string | null })[]
  tax_breakup?: {
    rate: number
    taxable: number
    total_tax: number
    parts: { label: string; rate: number; amount: number }[]
  }[]
  terms: Omit<PaymentTerm, "name" | "received_on">[]
  terms_note: string | null
  open_items: Omit<OpenItem, "name">[]
  requirements: string | null
  menus?: {
    menu_name: string
    menu_code: string | null
    meal_period: string
    food_type: string
    service_style: string
    cuisine: string | null
    pax: number
    chargeable: boolean
    inclusions: string | null
    exclusions: string | null
    courses: BanquetMenuCourse[]
  }[]
  notes?: string | null
  pack?: {
    deliver_by: string
    collect_after: string | null
    venue: string
    total_items: number
    groups: {
      group: string
      items: {
        item_name: string
        qty: number
        uom: string
        chargeable: boolean
        notes: string | null
        description: string | null
      }[]
    }[]
  }
  signatures?: { for: string; role: string }[]
  signed_on?: string | null
  receipts?: { date: string; kind: string; mode: string; amount: number; reference: string | null }[]
}


export interface MonthCell {
  name: string
  venue: string
  session: string
  status: FunctionStatus
  event_date: string
  end_date: string | null
  customer_name: string
  event_type: string
  event_name: string | null
  grand_total: number
  balance_due: number
  pax: number
  spans_day: boolean
}
export interface MonthAvailability {
  month: string
  start: string
  end: string
  dates: string[]
  utilisation: number
  venues: BanquetVenue[]
  rows: {
    venue: string
    venue_name: string
    venue_type: string
    capacity: number
    base_price: number
    session: string
    sold_days: number
    by_date: Record<string, MonthCell[]>
  }[]
}

export interface RegisterRow {
  name: string
  event_date: string
  end_date: string | null
  session: string
  status: FunctionStatus
  customer_name: string
  company: string | null
  customer_phone: string | null
  venue: string
  event_type: string
  event_name: string | null
  pax: number
  rate_per_pax: number
  subtotal: number
  discount_amount: number
  service_charge: number
  tax_amount: number
  grand_total: number
  advance_received: number
  balance_due: number
  food_cost: number
  service_cost: number
  total_cost: number
  input_tax_credit: number
  itc_eligible: 0 | 1
  net_cost: number
  gross_margin: number
  margin_percent: number
  customer: string | null
  refundable_deposit: number
  deposit_held: number
  deposit_refunded: number
  damage_amount: number
  damage_note: string | null
  closed_out_on: string | null
  closed_out_by: string | null
  quote_version: number
  source: string | null
  lost_reason: string | null
  /** receipts register only */
  parent?: string
  receipt_date?: string
  kind?: string
  mode?: string
  amount?: number
  signed_amount?: number
  reference?: string | null
}
export interface RegisterRollup {
  key: string
  count: number
  pax: number
  value: number
  received: number
}
export interface BanquetRegister {
  register: string
  title: string
  from: string
  to: string
  rows: RegisterRow[]
  totals: {
    count: number
    pax?: number
    value: number
    received?: number
    outstanding?: number
  }
  by_mode?: { mode: string; amount: number }[]
  by_venue?: RegisterRollup[]
  by_event_type?: RegisterRollup[]
  by_session?: RegisterRollup[]
  by_source?: RegisterRollup[]
}

export interface ReceiptDocument {
  header: {
    title: string
    reference: string
    receipt_no: string
    date: string
    printed_on: string
    amount_in_words: string
  }
  property: Record<string, string | null>
  customer: Record<string, string | null>
  event: Record<string, string | number | null>
  receipt: {
    kind: string
    mode: string
    amount: number
    reference: string | null
    received_by: string | null
  }
  running: {
    grand_total: number
    received: number
    deposit_held: number
    balance_due: number
  }
}

export interface MenuCard {
  header: { title: string; reference: string; printed_on: string }
  property: Record<string, string | null>
  event: Record<string, string | number | null>
  menus: NonNullable<BanquetDocument["menus"]>
  extras: {
    item_name: string
    description: string | null
    qty: number
    uom: string
    chargeable: boolean
  }[]
  notes: string | null
  signatures: { for: string; role: string }[]
}


export interface RecipeRow {
  name?: string
  ingredient: string
  qty: number
  note: string | null
}
export interface BanquetDish {
  name: string
  dish_name: string
  course_type: string
  food_type: string
  kitchen: string
  portion_per_pax: number
  cost_per_portion: number
  allergens: string | null
  description: string | null
  recipe: RecipeRow[]
}
export interface DishOption {
  dish: string
  dish_name: string
  food_type: string | null
  kitchen: string | null
  allergens: string | null
  cost_per_portion: number
  portion_per_pax: number
  supplement_per_pax: number
  is_default: boolean
  chosen: boolean
}
export interface MenuChoices {
  menu: string
  menu_name: string
  meal_period: string
  courses: {
    course: string
    choice_of: number
    is_live_counter: boolean
    free_text: string | null
    options: DishOption[]
    chosen_count: number
  }[]
}
export interface MenuCost {
  menu: string
  menu_name: string
  rate_per_pax: number
  cost_per_pax: number
  margin_per_pax: number
  margin_percent: number
  courses: { course: string; dishes: number; cost_per_pax: number; costed: boolean }[]
  uncosted_courses: string[]
}
export interface KitchenIndent {
  function: string
  customer_name: string
  event_date: string
  session: string
  venue: string
  pax: number
  total_cost: number
  shortfall_lines: number
  uncosted: string[]
  ingredients: {
    ingredient: string
    ingredient_name: string
    category: string | null
    uom: string
    required: number
    on_hand: number
    short_by: number
    cost: number
    for_dishes: string[]
  }[]
  by_kitchen: {
    kitchen: string
    dishes: {
      dish: string
      course: string
      food_type: string | null
      portions: number
      note: string | null
    }[]
  }[]
}
export interface FunctionEconomics {
  function: string
  pax: number
  revenue: {
    subtotal: number
    discount: number
    service_charge: number
    taxable: number
    tax: number
    grand_total: number
    complimentary: number
    supplementary: number
  }
  cost: {
    food: number
    service: number
    total: number
    input_tax: number
    itc_eligible: boolean
    net: number
  }
  margin: { gross: number; percent: number; per_pax: number }
  lines: {
    row: string
    item_name: string
    item_type: string
    uom: string
    quoted_qty: number
    actual_qty: number | null
    variance: number
    rate: number
    amount: number
    net_amount: number
    cost_rate: number
    cost_amount: number
    input_tax: number
    margin: number
    chargeable: boolean
    is_supplementary: boolean
  }[]
  uncosted_lines: string[]
}
export interface CustomerProfile {
  found: boolean
  guest?: {
    name: string
    full_name: string
    phone: string | null
    email: string | null
    vip: 0 | 1
    guest_notes: string | null
    guest_category: string | null
    city: string | null
    blacklisted: 0 | 1
    blacklist_reason: string | null
  }
  functions?: {
    name: string
    event_date: string
    event_type: string
    event_name: string | null
    venue: string
    session: string
    status: FunctionStatus
    grand_total: number
    balance_due: number
    company: string | null
  }[]
  stats?: {
    functions: number
    won: number
    lifetime_value: number
    average_value: number
    average_pax: number
    outstanding: number
    usual_venue: string | null
    usual_event: string | null
    room_stays: number
    last_event: string | null
  }
}

export interface LinkableGroup {
  name: string
  group_name: string
  company: string | null
  check_in_date: string
  check_out_date: string
  status: string
  /** already tied to another function */
  taken: boolean
}

const banquetCall = <T,>(method: string, params: Record<string, unknown> = {}) =>
  call<T>(`kamra.banquet.${method}`, {
    property: getCurrentProperty(),
    ...params,
  })

export const banquet = {
  catalogue: () => banquetCall<BanquetCatalogue>("banquet_catalogue"),
  saveMenu: (params: Record<string, unknown>) =>
    banquetCall<{ ok: boolean; name: string }>("save_banquet_menu", params),
  deleteMenu: (name: string) =>
    call<{ ok: boolean }>("kamra.banquet.delete_banquet_menu", { name }),
  saveService: (params: Record<string, unknown>) =>
    banquetCall<{ ok: boolean; name: string }>("save_service_item", params),
  deleteService: (name: string) =>
    call<{ ok: boolean }>("kamra.banquet.delete_service_item", { name }),

  createEnquiry: (params: Record<string, unknown>) =>
    banquetCall<{ ok: boolean; function: string; grand_total: number }>(
      "create_enquiry",
      params,
    ),
  sheet: (fn: string) =>
    call<FunctionSheet>("kamra.banquet.function_sheet", { function: fn }),
  update: (fn: string, fields: Record<string, unknown>) =>
    call<{ ok: boolean; grand_total: number; balance_due: number }>(
      "kamra.banquet.update_function",
      { function: fn, fields },
    ),
  setStatus: (fn: string, status: FunctionStatus, reason?: string) =>
    call<{ ok: boolean; status: FunctionStatus; from: string }>(
      "kamra.banquet.set_status",
      { function: fn, status, reason: reason ?? null },
    ),
  /** Completed -> Confirmed, with a reason (Revenue Manager / Finance /
   *  Hotel Admin only; logged). */
  reopen: (fn: string, reason: string) =>
    call<{ ok: boolean; status: FunctionStatus }>(
      "kamra.banquet.reopen_function",
      { function: fn, reason },
    ),
  linkableGroups: (fn: string) =>
    call<LinkableGroup[]>("kamra.banquet.linkable_groups", { function: fn }),
  linkGroup: (fn: string, group: string | null) =>
    call<{ ok: boolean; group_booking: string | null }>(
      "kamra.banquet.link_group",
      { function: fn, group_booking: group },
    ),

  addMenu: (fn: string, menu: string, opts: Record<string, unknown> = {}) =>
    call("kamra.banquet.add_menu", { function: fn, menu, ...opts }),
  addService: (fn: string, service: string, opts: Record<string, unknown> = {}) =>
    call("kamra.banquet.add_service", {
      function: fn,
      service_item: service,
      ...opts,
    }),
  saveItems: (fn: string, items: Partial<FunctionItem>[]) =>
    call("kamra.banquet.save_items", { function: fn, items }),
  removeItem: (fn: string, row: string) =>
    call("kamra.banquet.remove_item", { function: fn, row }),

  negotiate: (fn: string, params: Record<string, unknown>) =>
    call<{
      ok: boolean
      was: number
      now: number
      moved_by: number
      changes: string[]
    }>("kamra.banquet.negotiate", { function: fn, ...params }),
  saveOpenItems: (fn: string, rows: Partial<OpenItem>[]) =>
    call("kamra.banquet.save_open_items", { function: fn, rows }),
  setPaymentTerms: (fn: string, terms: Partial<PaymentTerm>[], note?: string) =>
    call("kamra.banquet.set_payment_terms", {
      function: fn,
      terms,
      note: note ?? null,
    }),
  defaultPaymentTerms: (fn: string) =>
    call("kamra.banquet.default_payment_terms", { function: fn }),
  recordReceipt: (fn: string, params: Record<string, unknown>) =>
    call<{ ok: boolean; received: number; balance_due: number }>(
      "kamra.banquet.record_receipt",
      { function: fn, ...params },
    ),
  assignGreenRoom: (fn: string, params: Record<string, unknown>) =>
    call("kamra.banquet.assign_green_room", { function: fn, ...params }),

  availability: (params: Record<string, unknown>) =>
    banquetCall<{ venues: AvailabilityVenue[] }>("venue_availability", params),
  calendar: (startDate?: string, days = 31) =>
    banquetCall<BanquetCalendarData>("banquet_calendar", {
      start_date: startDate ?? null,
      days,
    }),
  pipeline: (params: Record<string, unknown> = {}) =>
    banquetCall<BanquetPipeline>("banquet_pipeline", params),
  reminders: (days = 30) =>
    banquetCall<{ count: number; functions: ReminderRow[] }>(
      "banquet_reminders",
      { days },
    ),

  // the buy side: dishes, recipes, what a plate costs
  dishes: (courseType?: string) =>
    banquetCall<BanquetDish[]>("dish_library", {
      course_type: courseType ?? null,
    }),
  saveDish: (params: Record<string, unknown>) =>
    banquetCall<{ ok: boolean; name: string; cost_per_portion: number }>(
      "save_dish",
      params,
    ),
  deleteDish: (name: string) =>
    call<{ ok: boolean }>("kamra.banquet.delete_dish", { name }),
  recostDishes: () =>
    banquetCall<{ ok: boolean; recosted: number }>("recost_dishes"),
  menuCost: (menu: string, pax?: number) =>
    call<MenuCost>("kamra.banquet.menu_cost", { menu, pax: pax ?? 0 }),

  // what the customer chose
  menuChoices: (fn: string, menu: string) =>
    call<MenuChoices>("kamra.banquet.menu_choices", { function: fn, menu }),
  composeMenu: (fn: string, menu: string, picks: Record<string, unknown>[]) =>
    call<{
      ok: boolean
      chosen: number
      cost_per_pax: number
      supplement_per_pax: number
      grand_total: number
      margin_percent: number
    }>("kamra.banquet.compose_menu", { function: fn, menu, picks }),

  // the kitchen, and the night itself
  indent: (fn: string) =>
    call<KitchenIndent>("kamra.banquet.kitchen_indent", { function: fn }),
  issueIndent: (fn: string, outlet: string) =>
    call<{ ok: boolean; issued: number }>("kamra.banquet.issue_indent", {
      function: fn,
      outlet,
    }),
  recordConsumption: (
    fn: string,
    rows: Record<string, number>,
    paxActual?: number,
  ) =>
    call<{ ok: boolean; grand_total: number; changes: string[] }>(
      "kamra.banquet.record_consumption",
      { function: fn, rows, pax_actual: paxActual ?? null },
    ),
  addSupplementary: (fn: string, params: Record<string, unknown>) =>
    call<{ ok: boolean; grand_total: number; supplementary_total: number }>(
      "kamra.banquet.add_supplementary",
      { function: fn, ...params },
    ),
  economics: (fn: string) =>
    call<FunctionEconomics>("kamra.banquet.function_economics", {
      function: fn,
    }),

  // the customer as a person, not a string
  linkCustomer: (fn: string, guest?: string) =>
    call<{ ok: boolean; customer: string; customer_name: string }>(
      "kamra.banquet.link_customer",
      { function: fn, guest: guest ?? null },
    ),
  customerProfile: (params: { guest?: string; phone?: string }) =>
    banquetCall<CustomerProfile>("customer_profile", {
      guest: params.guest ?? null,
      phone: params.phone ?? null,
    }),

  closeOut: (fn: string, params: Record<string, unknown>) =>
    call<{
      ok: boolean
      status: FunctionStatus
      damage: number
      refunded: number
      deposit_held: number
      balance_due: number
    }>("kamra.banquet.close_out", { function: fn, ...params }),
  receiptDocument: (fn: string, receipt: string) =>
    call<ReceiptDocument>("kamra.banquet.receipt_document", {
      function: fn,
      receipt,
    }),
  menuCard: (fn: string) =>
    call<MenuCard>("kamra.banquet.menu_card", { function: fn }),
  monthAvailability: (month?: string) =>
    banquetCall<MonthAvailability>("month_availability", {
      month: month ?? null,
    }),
  register: (register: string, fromDate?: string, toDate?: string) =>
    banquetCall<BanquetRegister>("banquet_register", {
      register,
      from_date: fromDate ?? null,
      to_date: toDate ?? null,
    }),

  document: (fn: string, kind: DocumentKind) =>
    call<BanquetDocument>("kamra.banquet.banquet_document", {
      function: fn,
      kind,
    }),
  generateQuote: (fn: string, validDays = 15, note?: string) =>
    call<BanquetDocument>("kamra.banquet.generate_quote", {
      function: fn,
      valid_days: validDays,
      note: note ?? null,
    }),
  sendQuotation: (fn: string, channels: string[] = ["email"]) =>
    call<{
      ok: boolean
      sent: string[]
      quote_emailed_on: string
      quote_version: number
    }>("kamra.banquet_ops.send_quotation", {
      function: fn,
      channels,
    }),
  recordGuestResponse: (
    fn: string,
    outcome: "Confirmed" | "Changes Requested" | "Declined",
    opts?: { channel?: string; notes?: string; confirmStatus?: boolean },
  ) =>
    call<{
      ok: boolean
      customer_confirmed_on: string
      customer_confirm_outcome: string
      customer_confirm_channel: string
      status: { ok: boolean; status: string } | null
    }>("kamra.banquet_ops.record_guest_response", {
      function: fn,
      outcome,
      channel: opts?.channel ?? "Phone",
      notes: opts?.notes ?? null,
      confirm_status: opts?.confirmStatus ? 1 : 0,
    }),
  functionTasks: (fn: string) =>
    call<{
      function: string
      open: number
      done: number
      total: number
      departments: {
        department: string
        tasks: {
          name: string
          department: string
          title: string
          due_date: string | null
          status: string
          completed_on: string | null
          completed_by: string | null
        }[]
      }[]
    }>("kamra.banquet_ops.function_tasks", { function: fn }),
  completeFunctionTask: (task: string, done = true) =>
    call<{ ok: boolean; name: string; status: string }>(
      "kamra.banquet_ops.complete_function_task",
      { task, done: done ? 1 : 0 },
    ),
  generateBeo: (fn: string) =>
    call<BanquetDocument>("kamra.banquet.generate_beo", { function: fn }),
  generateInvoice: (fn: string) =>
    call<BanquetDocument>("kamra.banquet.generate_invoice", { function: fn }),
  postToFolio: (fn: string, folio?: string) =>
    call<{
      ok: boolean
      folio: string
      posted: { item_name: string; amount: number }[]
      settle_separately: { item_name: string; amount: number }[]
      note: string | null
    }>("kamra.banquet.post_to_folio", { function: fn, folio: folio ?? null }),
}

// --- Assistant conversations (full-page module) ---
export interface ChatMsg {
  role: "user" | "assistant"
  content: string
  actions?: { tool: string; ok: boolean }[]
  /** Stays and quotes the turn touched (kamra.assistant._turn_cards). */
  cards?: import("../components/AgentCards").AgentCard[]
  /** Tap answers under a guided question (components/AgentGuide). */
  choices?: import("../components/AgentGuide").Choice[]
}
export interface ConversationSummary {
  name: string
  title: string
  modified: string
}
export const listConversations = () =>
  call<ConversationSummary[]>("kamra.assistant.list_conversations", {
    property: getCurrentProperty(),
  })
export const getConversation = (name: string) =>
  call<{ name: string; title: string; messages: ChatMsg[] }>(
    "kamra.assistant.get_conversation",
    { name },
  )
export const createConversation = (title?: string) =>
  call<{ name: string; title: string }>("kamra.assistant.create_conversation", {
    property: getCurrentProperty(),
    title: title ?? "New chat",
  })
export const saveConversation = (
  name: string,
  messages: ChatMsg[],
  title?: string,
) =>
  call<{ ok: boolean }>("kamra.assistant.save_conversation", {
    name,
    messages,
    title: title ?? null,
  })
export const deleteConversation = (name: string) =>
  call<{ ok: boolean }>("kamra.assistant.delete_conversation", { name })

export const checkIn = (reservation: string) =>
  call("kamra.api.check_in", { reservation })

export const checkOut = (reservation: string) =>
  call("kamra.api.check_out", { reservation })

export const setHousekeepingStatus = (
  room: string,
  status: string,
  reason?: string,
  until_date?: string,
) => call("kamra.api.set_housekeeping_status", { room, status, reason, until_date })

export interface ShareSummary {
  group_id: string | null
  mode: "Split Equal" | "Primary Pays" | "Full Rate Each" | "Custom"
  currency: string
  decimals?: number
  can_manage: boolean
  members: {
    reservation: string
    guest_name: string
    folio: string | null
    primary: boolean
    custom_rate: number
    check_in: string
    check_out: string
  }[]
}

export interface ReservationDetail extends TariffReference {
  pending_refunds?: import("../components/PendingRefundStatus").PendingRefund[]
  walk_protected?: boolean
  relocation?: { property: string; reason: string; cost_minor: number; currency: string; reference: string | null } | null
  share?: ShareSummary | null
  name: string
  property_currency?: string
  rate_currency?: string
  /** set when the stay is one room of a group booking */
  group: { name: string; group_name: string; rooms: number; to_check_in: number } | null
  status: string
  hold_expires_on?: string | null
  hold_minutes?: number
  hold_max_minutes?: number
  hold_release_fee_policy?: string
  source: string | null
  channel: string | null
  booking_type: string | null
  property: string
  check_in_date: string
  check_out_date: string
  nights: number
  adults: number
  children: number
  room: string | null
  room_type: string | null
  original_room_type?: string
  room_type_to_charge_name?: string | null
  upgrade_type?: "None" | "Complimentary" | "Paid"
  room_type_name: string | null
  meal_plan: string | null
  /** The meal plan's label - meal_plan is its internal ID. */
  meal_plan_name?: string | null
  rate_plan: string | null
  /** the stay's plan by name, its category, and the plans Amend stay can
   * move it to (OPERA Stay Details' Rate Code list) */
  rate_plan_name?: string | null
  rate_category?: string | null
  rate_plans?: { name: string; rate_plan_name: string; code: string; rate_category?: string | null }[]
  special_requests: string | null
  eta: string | null
  /** Flagged late: the night audit holds it as Due In, not a no-show. */
  late_arrival?: number
  /** Everyone on the register and when each arrived / left */
  occupants?: { full_name: string; arrived_at: string | null; left_at: string | null }[]
  /** Set when an early check-out shortened the stay */
  booked_check_out_date?: string | null
  early_departure_reason?: string | null
  /** Room rate confirmed per night at booking - what the folio bills. */
  night_rates?: {
    date: string
    rate: number
    demand_premium_pct: number
    /** the night's room rate before the desk's discount, before tax */
    base_rate?: number
    /** the discount, on the basis the desk entered it (gross where rates include tax) */
    discount_amount?: number
    /** base and net on that same basis: entry_base_rate less discount_amount is entry_rate */
    entry_base_rate?: number
    entry_rate?: number
    /** the night's own Daily Details discount (blank: follows the stay) */
    discount_type?: "Percent" | "Amount" | null
    discount_value?: number
    discount_currency?: string | null
    /** the night's own reason (blank: the stay's) */
    discount_reason?: string | null
    contract_currency?: string
    contract_base_rate?: number
    contract_discount_amount?: number
    contract_rate?: number
    /** already on the folio: its discount is settled there */
    charged?: boolean
  }[]
  /** the desk's discount on the stay */
  discount?: {
    discount_type: "Percent" | "Amount" | null
    discount_value: number
    discount_currency?: string | null
    discount_reason: string | null
    fixed_rate: 0 | 1
    rate_currency?: string
    property_currency?: string
    fx_rate?: number
    contract_base_nightly?: number
    contract_discount_amount?: number
    contract_net_nightly?: number
  }
  /** the reason-code categories a discount and an agreed rate take (the
   *  property's settings, discount_reason_categories / agreed_rate_reason_categories) */
  reason_categories?: { discount?: string[]; agreed_rate?: string[] }
  precheckin_status: string | null
  precheckin_token: string | null
  amount_after_tax: number
  advance_paid: number
  company: string | null
  travel_agent: string | null
  room_number: string | null
  can_adjust_charged_nights?: boolean
  fx_residual?: boolean
  folio_name: string | null
  money: {
    balance_warning?: string
    total: number
    paid: number
    due: number
    has_folio: boolean
    // "folio" once the stay has started or ended with a folio; "none" when
    // a no-show / cancellation never opened one (nothing owed)
    source?: "folio" | "booking" | "none"
    /** No-show / cancelled with no folio: the advance to hand back. */
    refund_due?: number
  }
  /** Deposit before arrival (#114): expected by policy, received, still due. */
  deposit: import("../components/DepositPanel").DepositState
  /** the refundable security (damage) deposit; null if it could not be read */
  security_deposit: import("../components/SecurityDepositPanel").SecurityDepositState | null
  guest: {
    name: string
    full_name: string
    phone: string | null
    email: string | null
    vip: 0 | 1
    blacklisted: 0 | 1
    stays: number
    last_stay: string | null
  } | null
  booker: {
    name: string
    phone: string | null
    relation: string | null
    contact_preference: string | null
  } | null
  cancellation: {
    reason: string | null
    note: string | null
    number: string | null
    fee: number
    cancelled_on: string | null
  } | null
  id_document: string | null
  id_document_source: string | null
  id_document_on: string | null
  id_document_discarded: 0 | 1
  precheckin_verified_by: string | null
  precheckin_verified_on: string | null
  actions: {
    can_check_in: boolean
    can_check_out: boolean
    can_cancel: boolean
    can_no_show?: boolean
    can_quote: boolean
    can_amend: boolean
    can_confirm_hold?: boolean
    can_extend_hold?: boolean
    can_release_hold?: boolean
    /** may fix a rate over a plan that takes no discount (kamra.api._can_set_rate) */
    can_set_rate?: boolean
    can_reinstate: boolean
    /** same-day check-in with nothing on the bill (api.reverse_check_in) */
    can_reverse_check_in?: boolean
  }
  /** Things the desk should see but which must never gate an arrival. Kept
   *  apart from `actions` on purpose: a missing ID is a warning, not a
   *  capability, and conflating the two is how check-in quietly gets blocked. */
  warnings: {
    id_document_missing: boolean
    id_unverified: boolean
    channel_review_needed?: boolean
  }
  /** Set when an OTA modify or cancel needs front-desk review (held in-house/closed
   *  update, applied modify that removed a desk discount, or added nights priced
   *  without an unapproved discount). */
  channel_review_needed?: number
  channel_review_reason?: "update_not_applied" | "discount_removed" | "discount_review" | "restriction_mismatch" | null
  channel_reviews?: {
    name: string
    action_type: string
    reason?: "update_not_applied" | "discount_removed" | "discount_review" | "restriction_mismatch"
    rationale: string
    executed_at: string | null
  }[]
  /** Soft-required check-in steps still open (finish after the guest is in). */
  checkin_backfill: { step: string; title: string; tip: string }[]
  business_date?: string
  traces?: import("../components/TracesPanel").StayTraceItem[]
  alerts?: {
    blocking_count: number
    warning_count: number
    info_count: number
    items: import("../components/AlertBanner").GuestAlertItem[]
  }
}

export const reservationDetail = (name: string) =>
  call<ReservationDetail>("kamra.api.reservation_detail", { reservation: name })

export const clearChannelReview = (reservation: string) =>
  call<{ ok: boolean; reservation: string; channel_review_needed: number }>(
    "kamra.channel_manager.clear_channel_review",
    { reservation },
  )

/** The ID scan as a data URL. Served through a role-gated endpoint rather than
 *  its /private/files/ URL: Frappe would authorise that via the Reservation's
 *  doctype perms, which this site's Custom DocPerm rows deny to Front Desk. */
export const idDocumentImage = (reservation: string) =>
  call<{ data: string; captured_on: string }>("kamra.api.id_document_image", { reservation })

/** Images kept on the guest profile: an optional photo, the ID, the address proof. */
export type GuestFileKind = "photo" | "id" | "address"
export const guestFile = (guest: string, kind: GuestFileKind) =>
  call<{ data: string; is_image: boolean }>("kamra.guest_documents.guest_file", { guest, kind })
export const saveGuestFile = (guest: string, kind: GuestFileKind, data: string) =>
  call<{ ok: boolean }>("kamra.guest_documents.save_guest_file", { guest, kind, data })
export const removeGuestFile = (guest: string, kind: GuestFileKind) =>
  call<{ ok: boolean }>("kamra.guest_documents.remove_guest_file", { guest, kind })

export const verifyPrecheckin = (reservation: string) =>
  call<{ ok: boolean; status: string }>("kamra.api.verify_precheckin", { reservation })

export const developerInfo = () =>
  call<{ user: string; has_key: boolean; base_url: string }>(
    "kamra.api.developer_info",
  )

export const generateApiKey = () =>
  call<{ api_key: string; api_secret: string }>("kamra.api.generate_api_key")

/** What an amendment would do to the bill (amend_stay_preview /
 * room_move_preview). A booking bills the nightly rates confirmed at
 * booking; a change to what is sold re-quotes them, and the server refuses
 * the change unless the new price is confirmed. */
/** A rate plan's category (Rate Plan.rate_category, from the property's own
 * list; OPERA's Complimentary / House Use by default): a booking on one that
 * needs a sign-off is signed off by another manager with their PIN. */
export interface CompGovernance {
  require_employee_beneficiary?: boolean
  rate_category: string
  needs_supervisor: boolean
  agent: boolean
  supervisors: { user: string; full_name: string }[]
}

export interface BilledNightLine {
  name?: string
  folio?: string
  window_no?: number
  payee?: string
  charge_type: string
  total?: number | null
  idempotency_key?: string
  is_co_sharer?: boolean
  co_sharer_reservation?: string
  co_sharer_guest?: string
  settled_elsewhere?: boolean
  redacted?: boolean
}

export interface BilledNightItem {
  date: string
  state: "unconsumed" | "audited"
  total: number | null
  lines: BilledNightLine[]
}

export interface BilledNightFolioSummary {
  folio?: string
  credit?: number
  overage?: number
  repost?: number
  balance_before?: number
  balance_after?: number
  refund_due?: number
  settled_elsewhere?: boolean
  credit_notes?: string[]
  credited_amount?: number
  redacted?: boolean
}

export interface BilledNightCoSharer {
  reservation?: string
  guest_name?: string
  folio?: string
  nights?: string[]
  credit?: number
  redacted?: boolean
}

export interface BilledNightBlock {
  code: string
  reason: string
  folio?: string
  reservation?: string
  guest_name?: string
  invoice_number?: string
  is_erp_invoice?: boolean
  night: string
  line?: string
  amount?: number
  required_credit?: number
  credited_amount?: number
  credit_shortfall?: number
  unreadable_credit_notes?: boolean
  redacted?: boolean
}

export interface BilledNightNotice {
  code: string
  folio?: string
  charge?: string
  charge_type?: string
  stay_date?: string
  element_name?: string
  total?: number
  amount?: number
  message?: string
  redacted?: boolean
}

export interface AuditedSupervisor {
  user: string
  full_name: string
  has_pin?: boolean
  must_reset?: boolean
  locked?: boolean
}

export interface BilledNightsPlan {
  v: number
  token: string
  business_date: string
  nights: BilledNightItem[]
  credit_total: number | null
  overage_total?: number | null
  repost_total?: number | null
  net_credit_total?: number | null
  redacted?: boolean
  by_folio: BilledNightFolioSummary[]
  co_sharers?: BilledNightCoSharer[]
  blocked: BilledNightBlock[]
  reposted_packages?: {
    stay_date: string
    folio?: string
    element_name?: string
    gross?: number
    redacted?: boolean
  }[]
  requires: {
    confirm: boolean
    cashier_pin: boolean
    supervisor: boolean
  }
  audited_supervisors?: AuditedSupervisor[]
  notices: BilledNightNotice[]
}

export interface AddedNightPreview {
  date: string
  basis: "agreed" | "current"
  published_rate: number
  applied_rate: number
  discount: number
  currency?: string
}

export interface RepricePreview {
  current_amount: number
  new_amount: number
  difference: number
  needs_confirmation: boolean
  nights: { date: string; rate: number; demand_premium_pct: number }[]
  /** per-added-night pricing breakdown when extending a stay (P1-03) */
  added_nights?: AddedNightPreview[]
  extension_rate_policy?: "Carry agreed price" | "Current rate" | null
  desk_agreed?: AgreedTerms | null
  /** advance-billed nights outside the new dates across every folio */
  billed_nights?: BilledNightsPlan | null
  /** a discounted stay: the discount rules the amendment runs, and who can
   * sign them off when they need a manager (kamra.api._repriced_governance) */
  discount_governance?: DiscountGovernance | null
  needs_supervisor?: boolean
  supervisors?: { user: string; full_name: string }[]
  /** a new rate plan: its category's sign-off (Complimentary, House Use) */
  comp_governance?: CompGovernance | null
  /** a stay in house: what the rate-change policy does to nights already
   * on the folio (kept at their charged rate, or credited by Kamra) */
  charged_nights?: {
    policy: string
    nights: { date: string; charged: number; new: number; action: string }[]
    kept_difference: number
    credit_total: number
  }
}

/** Extract structured KMR-STAY-* refusal code from a server error, if present. */
export function stayWindowRefusalCode(err: unknown): string | null {
  const { body } = (err ?? {}) as { body?: string }
  if (typeof body === "string" && body) {
    try {
      const parsed = JSON.parse(body) as { refusal?: { code?: string } }
      if (typeof parsed?.refusal?.code === "string" && parsed.refusal.code.startsWith("KMR-STAY-")) {
        return parsed.refusal.code
      }
    } catch {
      /* ignore non-JSON body */
    }
  }
  const msg = err instanceof Error ? err.message : String(err ?? "")
  const m = msg.match(/\b(KMR-STAY-\d{3})\b/)
  return m ? m[1] : null
}

export const amendStayPreview = (
  reservation: string,
  check_in_date: string,
  check_out_date: string,
  opts?: { rate_plan?: string },
) =>
  call<RepricePreview>("kamra.api.amend_stay_preview", {
    reservation,
    check_in_date,
    check_out_date,
    ...(opts?.rate_plan ? { rate_plan: opts.rate_plan } : {}),
  })

export const amendStay = (
  reservation: string,
  check_in_date: string,
  check_out_date: string,
  confirm_price = 0,
  /** a manager's sign-off when the discount needs one (supervisorArgs), the
   * new rate plan, its own sign-off when its category needs one, and
   * stay-window reversal confirmation token / sign-off when nights are credited */
  signOff: {
    supervisor_user?: string
    supervisor_pin?: string
    rate_plan?: string
    staff_beneficiary?: string
    comp_supervisor_user?: string
    comp_supervisor_pin?: string
    confirm_reversal?: string
    pin?: string
    reversal_supervisor_user?: string
    reversal_supervisor_pin?: string
    reversal_reason?: string
  } = {},
) =>
  call<{ nights: number; amount_after_tax: number }>("kamra.api.amend_stay", {
    reservation,
    check_in_date,
    check_out_date,
    confirm_price,
    ...signOff,
  })

export interface GroupAmendRoomPreview {
  reservation: string
  guest_name: string
  room: string | null
  old_check_in: string
  old_check_out: string
  new_check_in?: string
  new_check_out?: string
  price_preview?: RepricePreview
  billed_nights: BilledNightsPlan | null
  credit_total: number | null
  blocked: BilledNightBlock[]
  token: string | null
  error?: string
}

export interface GroupAmendPreview {
  group_booking: string
  check_in_date: string
  check_out_date: string
  rooms: GroupAmendRoomPreview[]
  credit_total: number | null
  overage_total?: number | null
  repost_total?: number | null
  net_credit_total?: number | null
  nights_count: number
  has_blocked: boolean
  has_audited: boolean
  audited_supervisors?: AuditedSupervisor[]
  redacted?: boolean
}

export const groupAmendPreview = (
  group_booking: string,
  check_in_date: string,
  check_out_date: string,
  reservations?: string[],
) =>
  call<GroupAmendPreview>("kamra.api.group_amend_preview", {
    group_booking,
    check_in_date,
    check_out_date,
    ...(reservations?.length ? { reservations } : {}),
  })

export const groupAmendDates = (
  group_booking: string,
  check_in_date: string,
  check_out_date: string,
  opts: {
    reservations?: string[]
    confirm_price?: number
    reversal_tokens?: Record<string, string>
    pin?: string
    reversal_supervisor_user?: string
    reversal_supervisor_pin?: string
    reversal_reason?: string
  } = {},
) =>
  call<{
    results: { reservation: string; amended?: number; error?: string; skipped?: string; unchanged?: number }[]
  }>("kamra.api.group_amend_dates", {
    group_booking,
    check_in_date,
    check_out_date,
    confirm_price: opts.confirm_price ?? 1,
    ...(opts.reservations?.length ? { reservations: opts.reservations } : {}),
    ...(opts.reversal_tokens && Object.keys(opts.reversal_tokens).length
      ? { reversal_tokens: opts.reversal_tokens }
      : {}),
    ...(opts.pin ? { pin: opts.pin } : {}),
    ...(opts.reversal_supervisor_user ? { reversal_supervisor_user: opts.reversal_supervisor_user } : {}),
    ...(opts.reversal_supervisor_pin ? { reversal_supervisor_pin: opts.reversal_supervisor_pin } : {}),
    ...(opts.reversal_reason ? { reversal_reason: opts.reversal_reason } : {}),
  })

export interface AdvanceBillTargetFolio {
  folio?: string | null
  folio_type?: string
  window_no?: number
  payee?: string
  nights: string[]
  amount?: number | null
  redacted?: boolean
}

export interface AdvanceBillNightDetail {
  date: string
  folio?: string | null
  payee?: string | null
  total: number | null
  lines: {
    charge_type: string
    folio?: string | null
    folio_type?: string
    window_no?: number
    payee?: string
    amount?: number
    tax?: number
    total?: number
    redacted?: boolean
  }[]
  redacted?: boolean
}

export interface AdvanceBillPreview {
  reservation: string
  property: string
  status: string
  check_in_date: string
  check_out_date: string
  business_date: string
  requested_scope: string
  stay_nights: number
  nights: string[]
  already_posted: string[]
  night_details: AdvanceBillNightDetail[]
  estimated_amount: number | null
  target_folios: AdvanceBillTargetFolio[]
  require_cashier_pin: boolean
  redacted?: boolean
}

export const advanceBillPreview = (reservation: string, nights: string = "tonight") =>
  call<AdvanceBillPreview>("kamra.ledger.advance_bill_preview", { reservation, nights })

export const forceAdvanceBill = (reservation: string, nights: string, pin?: string) =>
  call<{ folio: string; nights_posted: string[]; amount: number; balance: number }>(
    "kamra.ledger.force_advance_bill",
    { reservation, nights, ...(pin ? { pin } : {}) },
  )

export interface ReverseUnusedNightsResult {
  dry_run: boolean
  reservation: string
  reversed: boolean
  billed_nights: BilledNightsPlan | null
  audited_supervisors?: AuditedSupervisor[]
  nights: string[]
  credit_total: number | null
  token?: string | null
  blocked?: BilledNightBlock[]
  by_folio?: BilledNightFolioSummary[]
  co_sharers?: BilledNightCoSharer[]
  reversals: { folio: string; original: string; reversal: string }[]
  withdrawn_allowances?: string[]
  approver?: string | null
}

export const reverseUnusedNights = (
  reservation: string,
  opts: {
    dry_run?: 0 | 1
    confirm_reversal?: string
    reason?: string
    pin?: string
    supervisor_user?: string
    supervisor_pin?: string
  } = {},
) =>
  call<ReverseUnusedNightsResult>("kamra.ledger.reverse_unused_nights", {
    reservation,
    dry_run: opts.dry_run ?? 1,
    ...(opts.confirm_reversal ? { confirm_reversal: opts.confirm_reversal } : {}),
    ...(opts.reason ? { reason: opts.reason } : {}),
    ...(opts.pin ? { pin: opts.pin } : {}),
    ...(opts.supervisor_user ? { supervisor_user: opts.supervisor_user } : {}),
    ...(opts.supervisor_pin ? { supervisor_pin: opts.supervisor_pin } : {}),
  })

export const setLateArrival = (reservation: string, late_arrival: boolean, eta?: string) =>
  call<{ ok: boolean }>("kamra.api.set_late_arrival", {
    reservation,
    late_arrival: late_arrival ? 1 : 0,
    ...(eta !== undefined ? { eta } : {}),
  })
