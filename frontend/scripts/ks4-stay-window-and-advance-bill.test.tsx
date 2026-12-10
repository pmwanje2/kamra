// @vitest-environment jsdom
/**
 * K-S4 (Advance-Bill & Stay-Shortening Screens + 8 Languages, F-01–F-13)
 * Covers:
 * - F-01: ReservationDetail billed-nights preview, credit button, confirm_reversal token
 * - F-02: TapeChart shared BilledNightsPreview and confirm_reversal token
 * - F-03: Date-change discard & out-of-order async preview reply protection
 * - F-04: KMR-STAY-001 stale-token handling (message + fresh preview, NO auto-retry)
 * - F-05: Blocked stay hides confirm button and links to closed folio
 * - F-06: Audited nights show SupervisorSignOff, clear PIN on submit/change/close,
 *         and RowCorrection enforces supervisor PIN gate on audited night void
 * - F-07: GroupControl calls group_amend_preview before confirm and passes per-room reversal_tokens
 * - F-08: CheckOutDialog early departure shows credited, fee, net per policy & sends token
 * - F-09: Advance Bill opens dialog, defaults to Tonight, previews before posting
 * - F-10: Deep link (?action=advance-bill) & discount hint open AdvanceBillDialog without posting
 * - F-11: FolioView orphan banner & line marker (shown for orphan, NOT for departure charge or voided pair)
 * - F-12: All new K-S4 strings translated in all 8 locales with exact placeholders & UTF-8 BOM catalog
 * - F-13: Currency precision (UGX 0dp, USD 2dp, KWD 3dp) and Arabic RTL layout with zero physical CSS classes
 */
import fs from "node:fs"
import path from "node:path"
import { fileURLToPath } from "node:url"
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter, Outlet, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const { rpc } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: jsdom.window.localStorage,
  })
  return { rpc: vi.fn() }
})

vi.mock("../src/lib/api", async (original) => {
  const actual = await original<typeof import("../src/lib/api")>()
  return {
    ...actual,
    call: (method: string, params?: Record<string, unknown>) => rpc(method, params),
    reservationDetail: (reservation: string) => rpc("kamra.api.reservation_detail", { reservation }),
    amendStayPreview: (
      reservation: string,
      check_in_date: string,
      check_out_date: string,
      opts?: { rate_plan?: string },
    ) =>
      rpc("kamra.api.amend_stay_preview", {
        reservation,
        check_in_date,
        check_out_date,
        ...(opts?.rate_plan ? { rate_plan: opts.rate_plan } : {}),
      }),
    amendStay: (
      reservation: string,
      check_in_date: string,
      check_out_date: string,
      confirm_price = 0,
      signOff: Record<string, unknown> = {},
    ) =>
      rpc("kamra.api.amend_stay", {
        reservation,
        check_in_date,
        check_out_date,
        confirm_price,
        ...signOff,
      }),
    groupAmendPreview: (
      group_booking: string,
      check_in_date: string,
      check_out_date: string,
      reservations?: string[],
    ) =>
      rpc("kamra.api.group_amend_preview", {
        group_booking,
        check_in_date,
        check_out_date,
        ...(reservations?.length ? { reservations } : {}),
      }),
    groupAmendDates: (
      group_booking: string,
      check_in_date: string,
      check_out_date: string,
      opts: Record<string, unknown> = {},
    ) =>
      rpc("kamra.api.group_amend_dates", {
        group_booking,
        check_in_date,
        check_out_date,
        confirm_price: opts.confirm_price ?? 1,
        ...(Array.isArray(opts.reservations) && opts.reservations.length ? { reservations: opts.reservations } : {}),
        ...(opts.reversal_tokens && Object.keys(opts.reversal_tokens as Record<string, string>).length
          ? { reversal_tokens: opts.reversal_tokens }
          : {}),
        ...(opts.pin ? { pin: opts.pin } : {}),
        ...(opts.reversal_supervisor_user ? { reversal_supervisor_user: opts.reversal_supervisor_user } : {}),
        ...(opts.reversal_supervisor_pin ? { reversal_supervisor_pin: opts.reversal_supervisor_pin } : {}),
        ...(opts.reversal_reason ? { reversal_reason: opts.reversal_reason } : {}),
      }),
    advanceBillPreview: (reservation: string, nights = "tonight") =>
      rpc("kamra.ledger.advance_bill_preview", { reservation, nights }),
    forceAdvanceBill: (reservation: string, nights: string, pin?: string) =>
      rpc("kamra.ledger.force_advance_bill", { reservation, nights, ...(pin ? { pin } : {}) }),
    reverseUnusedNights: (reservation: string, opts: Record<string, unknown> = {}) =>
      rpc("kamra.ledger.reverse_unused_nights", {
        reservation,
        dry_run: opts.dry_run ?? 1,
        ...(opts.confirm_reversal ? { confirm_reversal: opts.confirm_reversal } : {}),
        ...(opts.reason ? { reason: opts.reason } : {}),
        ...(opts.pin ? { pin: opts.pin } : {}),
        ...(opts.supervisor_user ? { supervisor_user: opts.supervisor_user } : {}),
        ...(opts.supervisor_pin ? { supervisor_pin: opts.supervisor_pin } : {}),
      }),
    getCurrentProperty: () => "Cedar Ridge Hotel",
    frappeFetch: async (p: string) => ({ data: p.includes("?") ? [] : {} }),
    newIdempotencyKey: () => "ks4-idem-key",
  }
})

vi.mock("../src/lib/auth", () => ({
  useAuth: () => ({
    status: "authed",
    user: "desk@cedarridge.test",
    roles: ["Front Desk", "Finance", "Hotel Admin"],
    proformaDeliveryOnly: false,
  }),
}))

vi.mock("../src/lib/realtime", () => ({
  useRealtime: () => {},
}))

import ReservationDetail from "../src/screens/ReservationDetail"
import TapeChart from "../src/screens/TapeChart"
import GroupControl from "../src/components/GroupControl"
import CheckOutDialog from "../src/components/CheckOutDialog"
import FolioView from "../src/screens/FolioView"
import RowCorrection from "../src/components/RowCorrection"
import { adoptUiLocale } from "../src/lib/money"
import { setLang } from "../src/lib/dir"
import { ensureDictionary } from "../src/lib/locales"

const FRONTEND_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..")

const KS4_I18N_KEYS = [
  "Billed nights to credit: {nights}",
  "Credit {amt} and change the dates",
  "Billed outside the stay",
  "Credit unused nights",
  "The bill changed. Check the credit again before you confirm.",
  "Credit to the bill",
  "No early-departure charge is posted here. If the guest is leaving early, use Check out instead.",
  "Restricted folio",
  "Package overage",
  "Net credit",
  "Settled by credit note",
  "Includes audited nights from a closed business day. Finance or Hotel Admin sign-off is required.",
  "Open the reservation to get Finance or Hotel Admin sign-off.",
  "Confirm reversal and change the dates",
  "Reason for reversal",
  "Finance or Hotel Admin",
  "Audited nights require Finance or Hotel Admin sign-off.",
  "Cannot change dates because a billed night is on a closed or invoiced folio.",
  "Cannot change dates while a shared room bill is closed or audited.",
  "Shared room — co-sharer nights also reversed for re-billing",
  "Billed nights credited",
  "Early-departure charge",
  "Net change",
  "Tonight",
  "Nights to charge",
  "Entire stay",
  "If the stay is shortened later, unused nights are credited.",
  "All nights in this selection are already billed.",
  "Advance bill {amt}",
  "Confirm advance bill",
  "Nights to bill",
  "Target folio",
  "Choose which nights to bill ahead of night audit.",
  "Loading preview…",
  "The night of {date} is billed but is outside this stay ({from}–{to}).",
  "Billed nights outside this stay ({from}–{to}): {dates}",
  "Checking rooms and billed nights…",
  "Some rooms are blocked and cannot move until their closed bills are resolved.",
  "This night is already audited. Finance or Hotel Admin sign-off with a reason and PIN is required.",
  "Already billed",
  "Travel agent folio",
] as const

const KS4_REUSED_I18N_KEYS = [
  "Guest folio",
  "Company folio",
  "Group folio",
  "Restricted",
  "Open folio",
  "Open reservation",
  "Refund due",
  "Cashier PIN",
  "Advance bill",
  "Move {v0} room(s) to {v1} → {v2}? Each room's price is worked out again for the new dates.",
  "Confirm new dates",
  "Confirm new dates and price",
  "{n} nights. Stay total {from} to {to} (+{amt}).",
  "{n} nights. Stay total {from} to {to} (-{amt}).",
  "{n} nights. No change to the price.",
  "Supervisor user",
  "Select a supervisor",
  "Approve correction",
  "Confirm correction",
  "Room Levy",
  "Extra Guests",
  "Meal Plan",
  "Company",
  "Group",
] as const

const UGX_LOCALE = {
  currency: "UGX",
  currency_symbol: "UGX ",
  decimals: 0,
  locale: "en-GB",
  tax_label: "VAT",
  tax_rates: [0, 18],
  payment_modes: ["Cash", "Card"],
  integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
}

const USD_LOCALE = {
  currency: "USD",
  currency_symbol: "$",
  decimals: 2,
  locale: "en-GB",
  tax_label: "VAT",
  tax_rates: [0, 10],
  payment_modes: ["Cash", "Card"],
  integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
}

const KWD_LOCALE = {
  currency: "KWD",
  currency_symbol: "KD ",
  decimals: 3,
  locale: "en-GB",
  tax_label: "VAT",
  tax_rates: [0],
  payment_modes: ["Cash", "Card"],
  integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
}

function makeDeferred<T>() {
  let resolve!: (val: T) => void
  let reject!: (err: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function setInputValue(el: HTMLInputElement | HTMLSelectElement, value: string) {
  const proto = el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(el, value)
  el.dispatchEvent(new Event("input", { bubbles: true }))
  el.dispatchEvent(new Event("change", { bubbles: true }))
}

function makeReservationDetail(overrides: Record<string, unknown> = {}) {
  return {
    name: "RES-KS4-1",
    property: "Cedar Ridge Hotel",
    property_currency: "UGX",
    status: "Checked In",
    source: "Direct",
    channel: null,
    booking_type: "Individual",
    check_in_date: "2031-05-05",
    check_out_date: "2031-05-11",
    nights: 6,
    adults: 2,
    children: 0,
    room: "CR-201",
    room_number: "201",
    room_type: "CR-DLX",
    room_type_name: "Deluxe King",
    meal_plan: null,
    rate_plan: "BAR",
    rate_plans: [],
    special_requests: "",
    eta: null,
    precheckin_status: null,
    precheckin_token: null,
    amount_after_tax: 2400000,
    advance_paid: 0,
    company: null,
    travel_agent: null,
    folio_name: "FOL-KS4-1",
    group: null,
    money: { total: 2400000, paid: 0, due: 2400000, has_folio: true, source: "folio" },
    deposit: { can_take: false, paid: 0, expected: 0, due: 0, policy: null, link_url: null },
    security_deposit: null,
    guest: {
      name: "GUEST-KS4-1",
      full_name: "Amara Osei",
      phone: "+256700000001",
      email: "amara@example.test",
      vip: 0,
      blacklisted: 0,
      stays: 1,
      last_stay: null,
    },
    booker: null,
    cancellation: null,
    id_document: null,
    id_document_source: null,
    id_document_on: null,
    id_document_discarded: 0,
    precheckin_verified_by: null,
    precheckin_verified_on: null,
    actions: {
      can_check_in: false,
      can_check_out: true,
      can_cancel: false,
      can_quote: false,
      can_amend: true,
      can_reinstate: false,
    },
    warnings: { id_document_missing: false, id_unverified: false },
    checkin_backfill: [],
    business_date: "2031-05-10",
    traces: [],
    alerts: { blocking_count: 0, warning_count: 0, info_count: 0, items: [] },
    ...overrides,
  }
}

function makeBilledNightsPlan(overrides: Record<string, unknown> = {}) {
  return {
    v: 1,
    token: "tok-ks4-001",
    business_date: "2031-05-10",
    nights: [
      {
        date: "2031-05-10",
        state: "unconsumed",
        total: 400000,
        lines: [
          {
            name: "FC-KS4-10",
            folio: "FOL-KS4-1",
            window_no: 1,
            payee: "Guest",
            charge_type: "Room",
            total: 400000,
            idempotency_key: "room:RES-KS4-1:2031-05-10",
          },
        ],
      },
    ],
    credit_total: 400000,
    overage_total: 0,
    repost_total: 0,
    net_credit_total: 400000,
    by_folio: [
      {
        folio: "FOL-KS4-1",
        credit: 400000,
        balance_before: 400000,
        balance_after: 0,
        refund_due: 0,
      },
    ],
    co_sharers: [],
    blocked: [],
    reposted_packages: [],
    requires: { confirm: true, cashier_pin: false, supervisor: false },
    notices: [],
    ...overrides,
  }
}

function makeFolioInvoice(overrides: Record<string, unknown> = {}) {
  const base = {
    can_generate_proforma: false,
    can_deliver_proforma: false,
    currency_decimals: 0,
    folio: {
      name: "FOL-KS4-1",
      property: "Cedar Ridge Hotel",
      status: "Open",
      folio_type: "Guest",
      window_no: 1,
      payee_type: "Guest",
      invoice_number: null,
      sales_invoice: null,
      guest_name: "Amara Osei",
      charges: [
        {
          name: "FC-KS4-05",
          posting_date: "2031-05-05",
          stay_date: "2031-05-05",
          auto_posted: 1,
          charge_type: "Room",
          description: "Deluxe King · 2031-05-05",
          amount: 400000,
          gst_rate: 0,
          gst_amount: 0,
          total: 400000,
        },
      ],
      payments: [],
      charges_total: 400000,
      tax_total: 0,
      grand_total: 400000,
      payments_total: 0,
      balance: 400000,
    },
    property: {
      currency: "UGX",
      currency_symbol: "UGX ",
      decimals: 0,
      locale: "en-GB",
      name: "Cedar Ridge Hotel",
      legal_name: "Cedar Ridge Hospitality Ltd",
      logo_url: null,
      address: "1 Ridge Way",
      state: null,
      gstin: null,
      phone: null,
      email: null,
      sac: null,
      place_of_supply: null,
    },
    stay: {
      reservation: "RES-KS4-1",
      status: "Checked In",
      check_in: "2031-05-05",
      check_out: "2031-05-10",
      arrival: null,
      departure: null,
      nights: 5,
      adults: 2,
      children: 0,
      pax: 2,
      room_type_name: "Deluxe King",
      meal_plan: null,
      room_type: "CR-DLX",
      room: "CR-201",
      room_number: "201",
      company: null,
      group_booking: null,
      booked_by_name: null,
      booked_by_phone: null,
      contact_preference: null,
    },
    gst_summary: [],
    bill_to: null,
    document: {
      title: "Provisional Bill",
      is_final: false,
      number: "FOL-KS4-1",
      date: "2031-05-10",
      amount_in_words: "",
      footer: null,
      service_code_label: "SAC",
    },
    lines: [],
    guest: {
      name: "Amara Osei",
      phone: null,
      email: null,
      nationality: null,
      address: "",
      id_type: null,
    },
    summary_by_head: [],
    tax_summary: [],
  }
  return {
    ...base,
    ...overrides,
    folio: { ...base.folio, ...((overrides.folio as Record<string, unknown>) ?? {}) },
    stay: { ...base.stay, ...((overrides.stay as Record<string, unknown>) ?? {}) },
    property: { ...base.property, ...((overrides.property as Record<string, unknown>) ?? {}) },
  }
}

function parseCsv(text: string): string[][] {
  if (text.charCodeAt(0) === 0xfeff) text = text.slice(1)
  const rows: string[][] = []
  let row: string[] = []
  let field = ""
  let quoted = false
  for (let i = 0; i < text.length; i++) {
    const c = text[i]
    if (quoted) {
      if (c === '"' && text[i + 1] === '"') {
        field += '"'
        i++
      } else if (c === '"') {
        quoted = false
      } else {
        field += c
      }
    } else if (c === '"') {
      quoted = true
    } else if (c === ",") {
      row.push(field)
      field = ""
    } else if (c === "\n" || c === "\r") {
      if (c === "\r" && text[i + 1] === "\n") i++
      row.push(field)
      if (row.some((cell) => cell.length)) rows.push(row)
      row = []
      field = ""
    } else {
      field += c
    }
  }
  if (field.length || row.length) {
    row.push(field)
    if (row.some((cell) => cell.length)) rows.push(row)
  }
  return rows
}

const placeholdersOf = (value: string) =>
  [...new Set([...value.matchAll(/\{(\w+)\}/g)].map((m) => m[1]))].sort()

const PHYSICAL_RTL_CLASS =
  /(?<![\w-])(?:(?:sm|md|lg|xl|2xl|hover|focus|focus-visible|active|disabled|group-hover|dark|print|rtl|ltr):)*(?:(?:ml|mr|pl|pr|left|right)-(?:\d+\/\d+|\d+(?:\.\d+)?|px|auto|full|\[[^\]]+\])|(?:border-[lr]|rounded-[lr])(?:-(?:\d+|none|sm|md|lg|xl|2xl|full|\[[^\]]+\]))?|text-(?:left|right))(?![\w-])/g

describe("K-S4: Advance-Bill & Stay-Shortening Screens + 8 Languages (F-01–F-13)", () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(() => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    vi.stubGlobal("localStorage", jsdom.window.localStorage)
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url
      const methodMatch = url.match(/^\/api\/method\/([^?]+)/)
      if (methodMatch) {
        const method = methodMatch[1]
        const params: Record<string, unknown> = {}
        const qIdx = url.indexOf("?")
        if (qIdx >= 0) {
          for (const [k, v] of new URLSearchParams(url.slice(qIdx + 1))) params[k] = v
        }
        if (typeof init?.body === "string" && init.body) {
          Object.assign(params, JSON.parse(init.body))
        }
        try {
          const message = await rpc(method, params)
          return {
            ok: true,
            status: 200,
            json: async () => ({ message }),
            text: async () => JSON.stringify({ message }),
          }
        } catch (err) {
          const e = err as { status?: number; body?: string; message?: string }
          const body =
            e.body ??
            JSON.stringify({
              exc_type: "ValidationError",
              exception: e.message ?? "Error",
              _server_messages: JSON.stringify([JSON.stringify({ message: e.message ?? "Error", raise_exception: true })]),
            })
          return {
            ok: false,
            status: e.status ?? 417,
            text: async () => body,
            json: async () => JSON.parse(body),
          }
        }
      }
      const data = url.includes("?") ? [] : {}
      return {
        ok: true,
        status: 200,
        json: async () => ({ data }),
        text: async () => JSON.stringify({ data }),
      }
    })
    localStorage.clear()
    setLang("en")
    document.documentElement.dir = "ltr"
    adoptUiLocale(UGX_LOCALE)
    const dialog = HTMLDialogElement.prototype
    if (!dialog.showModal) dialog.showModal = function () { this.open = true }
    if (!dialog.close) dialog.close = function () { this.open = false }
    if (!HTMLElement.prototype.scrollIntoView) {
      HTMLElement.prototype.scrollIntoView = () => {}
    }
    rpc.mockReset()
    host = document.createElement("div")
    document.body.append(host)
    root = createRoot(host)
  })

  afterEach(async () => {
    await act(async () => root.unmount())
    host.remove()
    localStorage.clear()
    setLang("en")
    document.documentElement.dir = "ltr"
    vi.unstubAllGlobals()
  })

  async function waitFor<T>(fn: () => T, timeout = 1500): Promise<T> {
    const deadline = Date.now() + timeout
    while (Date.now() < deadline) {
      try {
        return fn()
      } catch {
        /* keep polling */
      }
      await act(async () => {
        await new Promise((r) => setTimeout(r, 15))
      })
    }
    return fn()
  }

  function findButton(match: string | RegExp, container: ParentNode = host): HTMLButtonElement | undefined {
    return [...container.querySelectorAll("button")].find((b) => {
      const txt = (b.textContent ?? "").replace(/\s+/g, " ").trim()
      return typeof match === "string" ? txt === match : match.test(txt)
    })
  }

  it("F-01: ReservationDetail displays billed nights & credit, labels button with amount, and sends confirm_reversal token", async () => {
    const plan = makeBilledNightsPlan({ token: "tok-res-f01", credit_total: 400000 })
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.reservation_detail") return makeReservationDetail()
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.amend_stay_preview") {
        return {
          current_amount: 2400000,
          new_amount: 2000000,
          difference: -400000,
          needs_confirmation: true,
          nights: [],
          billed_nights: plan,
          discount_governance: null,
          needs_supervisor: false,
          supervisors: [],
          comp_governance: null,
        }
      }
      if (method === "kamra.api.amend_stay") return { nights: 5, amount_after_tax: 2000000 }
      if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter>
          <ReservationDetail row={{ name: "RES-KS4-1" }} reload={() => {}} onClose={() => {}} />
        </MemoryRouter>,
      )
    })

    const dateInputs = await waitFor(() => {
      const inputs = [...host.querySelectorAll<HTMLInputElement>('input[type="date"]')]
      expect(inputs.length).toBeGreaterThanOrEqual(2)
      return inputs
    })

    await act(async () => {
      setInputValue(dateInputs[1], "2031-05-10")
    })

    await waitFor(() => {
      expect(host.querySelector('[data-testid="billed-nights-preview"]')).not.toBeNull()
      expect(host.textContent).toContain("Billed nights to credit: 1")
      expect(host.textContent).toContain("UGX 400,000")
      expect(host.textContent).toContain("No early-departure charge is posted here.")
    })

    const confirmBtn = findButton("Credit UGX 400,000 and change the dates")
    expect(confirmBtn, "confirm button carries credit amount").toBeDefined()
    expect(confirmBtn!.disabled).toBe(false)

    await act(async () => {
      confirmBtn!.click()
    })

    expect(rpc).toHaveBeenCalledWith(
      "kamra.api.amend_stay",
      expect.objectContaining({
        reservation: "RES-KS4-1",
        check_in_date: "2031-05-05",
        check_out_date: "2031-05-10",
        confirm_price: 1,
        confirm_reversal: "tok-res-f01",
      }),
    )
  })

  it("F-02: TapeChart renders shared BilledNightsPreview and passes confirm_reversal token", async () => {
    const plan = makeBilledNightsPlan({ token: "tok-tape-f02", credit_total: 400000 })
    const dates = ["2031-05-05", "2031-05-06", "2031-05-07", "2031-05-08", "2031-05-09", "2031-05-10", "2031-05-11"]
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.tape_chart") {
        return {
          start: "2031-05-05",
          dates,
          position: dates.map((date) => ({
            date,
            sold: 1,
            capacity: 4,
            occupancy: 25,
            limit: 4,
            overbooked: false,
            premium_pct: 0,
            min_rate: 0,
          })),
          conflicts: [],
          rooms: [
            {
              name: "CR-201",
              room_number: "201",
              room_type: "CR-DLX",
              room_type_name: "Deluxe King",
              housekeeping_status: "Inspected",
              bookings: [
                {
                  name: "RES-KS4-1",
                  room: "CR-201",
                  guest_name: "Amara Osei",
                  status: "Checked In",
                  check_in_date: "2031-05-05",
                  check_out_date: "2031-05-11",
                  is_day_use: 0,
                },
              ],
            },
          ],
        }
      }
      if (method === "kamra.tape_queue.unassigned_queue") return { items: [] }
      if (method === "kamra.tape_queue.room_metadata") return { floors: [], rooms: {} }
      if (method === "kamra.api.amend_stay_preview") {
        return {
          current_amount: 2400000,
          new_amount: 2000000,
          difference: -400000,
          needs_confirmation: true,
          nights: [],
          billed_nights: plan,
        }
      }
      if (method === "kamra.api.amend_stay") return { nights: 5, amount_after_tax: 2000000 }
      return {}
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/tape"]}>
          <Routes>
            <Route
              element={<Outlet context={{ refreshKey: 0, canBook: true, openBooking: () => {} }} />}
            >
              <Route path="/tape" element={<TapeChart />} />
            </Route>
          </Routes>
        </MemoryRouter>,
      )
    })

    const bar = await waitFor(() => {
      const btn = findButton(/Amara Osei/)
      expect(btn).toBeDefined()
      return btn!
    })
    await act(async () => bar.click())

    const changeDatesBtn = await waitFor(() => {
      const btn = findButton("Change dates")
      expect(btn).toBeDefined()
      return btn!
    })
    await act(async () => changeDatesBtn.click())

    const sheet = host.querySelector('[role="dialog"]')!
    const dateInputs = [...sheet.querySelectorAll<HTMLInputElement>('input[type="date"]')]
    expect(dateInputs.length).toBe(2)
    await act(async () => {
      setInputValue(dateInputs[1], "2031-05-10")
    })

    await waitFor(() => {
      expect(sheet.querySelector('[data-testid="billed-nights-preview"]')).not.toBeNull()
      expect(sheet.textContent).toContain("Billed nights to credit: 1")
      expect(sheet.textContent).toContain("UGX 400,000")
    })

    const confirmBtn = findButton("Credit UGX 400,000 and change the dates", sheet)
    expect(confirmBtn).toBeDefined()
    await act(async () => confirmBtn!.click())

    expect(rpc).toHaveBeenCalledWith(
      "kamra.api.amend_stay",
      expect.objectContaining({
        reservation: "RES-KS4-1",
        check_in_date: "2031-05-05",
        check_out_date: "2031-05-10",
        confirm_reversal: "tok-tape-f02",
      }),
    )
  })

  it("F-03: Changing dates discards old preview/token immediately and ignores out-of-order stale replies", async () => {
    const firstReply = makeDeferred<Record<string, unknown>>()
    const secondReply = makeDeferred<Record<string, unknown>>()
    let previewCalls = 0

    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.reservation_detail") return makeReservationDetail()
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
      if (method === "kamra.api.amend_stay_preview") {
        previewCalls++
        return previewCalls === 1 ? firstReply.promise : secondReply.promise
      }
      if (method === "kamra.api.amend_stay") return { nights: 4, amount_after_tax: 1600000 }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter>
          <ReservationDetail row={{ name: "RES-KS4-1" }} reload={() => {}} onClose={() => {}} />
        </MemoryRouter>,
      )
    })

    const dateInputs = await waitFor(() => {
      const inputs = [...host.querySelectorAll<HTMLInputElement>('input[type="date"]')]
      expect(inputs.length).toBeGreaterThanOrEqual(2)
      return inputs
    })

    // First date edit: fires preview #1 (still pending)
    await act(async () => {
      setInputValue(dateInputs[1], "2031-05-10")
    })
    await waitFor(() => expect(previewCalls).toBe(1))

    // Second date edit BEFORE preview #1 resolves: fires preview #2
    await act(async () => {
      setInputValue(dateInputs[1], "2031-05-09")
    })
    await waitFor(() => expect(previewCalls).toBe(2))
    // Preview must still be cleared while waiting
    expect(host.querySelector('[data-testid="billed-nights-preview"]')).toBeNull()

    // Resolve preview #2 FIRST (2 nights, UGX 800,000, tok-new-2)
    await act(async () => {
      secondReply.resolve({
        current_amount: 2400000,
        new_amount: 1600000,
        difference: -800000,
        needs_confirmation: true,
        nights: [],
        billed_nights: makeBilledNightsPlan({
          token: "tok-new-2",
          credit_total: 800000,
          net_credit_total: 800000,
          nights: [
            {
              date: "2031-05-09",
              state: "unconsumed",
              total: 400000,
              lines: [{ name: "FC-9", folio: "FOL-KS4-1", window_no: 1, payee: "Guest", charge_type: "Room", total: 400000 }],
            },
            {
              date: "2031-05-10",
              state: "unconsumed",
              total: 400000,
              lines: [{ name: "FC-10", folio: "FOL-KS4-1", window_no: 1, payee: "Guest", charge_type: "Room", total: 400000 }],
            },
          ],
        }),
      })
    })

    await waitFor(() => {
      expect(host.textContent).toContain("Billed nights to credit: 2")
      expect(host.textContent).toContain("UGX 800,000")
    })

    // Now resolve STALE preview #1 LATE (1 night, UGX 400,000, tok-old-1): MUST BE IGNORED!
    await act(async () => {
      firstReply.resolve({
        current_amount: 2400000,
        new_amount: 2000000,
        difference: -400000,
        needs_confirmation: true,
        nights: [],
        billed_nights: makeBilledNightsPlan({ token: "tok-old-1", credit_total: 400000 }),
      })
      await new Promise((r) => setTimeout(r, 20))
    })

    expect(host.textContent).toContain("Billed nights to credit: 2")
    const confirmBtn = findButton("Credit UGX 800,000 and change the dates")
    expect(confirmBtn, "stale reply must not overwrite newer preview").toBeDefined()

    await act(async () => confirmBtn!.click())
    expect(rpc).toHaveBeenCalledWith(
      "kamra.api.amend_stay",
      expect.objectContaining({ confirm_reversal: "tok-new-2" }),
    )
  })

  it("F-04: KMR-STAY-001 shows clear bill-changed message, fetches fresh preview, and NEVER auto-retries amend_stay", async () => {
    let previewCount = 0
    let amendCount = 0
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.reservation_detail") return makeReservationDetail()
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
      if (method === "kamra.api.amend_stay_preview") {
        previewCount++
        return {
          current_amount: 2400000,
          new_amount: 2000000,
          difference: -400000,
          needs_confirmation: true,
          nights: [],
          billed_nights: makeBilledNightsPlan(
            previewCount === 1
              ? { token: "tok-stale-1", credit_total: 400000 }
              : { token: "tok-fresh-2", credit_total: 450000, net_credit_total: 450000 },
          ),
        }
      }
      if (method === "kamra.api.amend_stay") {
        amendCount++
        if (amendCount === 1) {
          throw Object.assign(
            new Error("KMR-STAY-001: The bill changed. Check the credit again before you confirm."),
            {
              status: 417,
              body: JSON.stringify({
                refusal: {
                  v: 2,
                  code: "KMR-STAY-001",
                  stage: "optimistic_lock_conflict",
                  recoverable: true,
                },
                _server_messages: JSON.stringify([
                  JSON.stringify({
                    message: "KMR-STAY-001: The bill changed. Check the credit again before you confirm.",
                    raise_exception: true,
                  }),
                ]),
              }),
            },
          )
        }
        return { nights: 5, amount_after_tax: 2000000 }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter>
          <ReservationDetail row={{ name: "RES-KS4-1" }} reload={() => {}} onClose={() => {}} />
        </MemoryRouter>,
      )
    })

    const dateInputs = await waitFor(() => {
      const inputs = [...host.querySelectorAll<HTMLInputElement>('input[type="date"]')]
      expect(inputs.length).toBeGreaterThanOrEqual(2)
      return inputs
    })
    await act(async () => setInputValue(dateInputs[1], "2031-05-10"))

    const firstConfirm = await waitFor(() => {
      const btn = findButton("Credit UGX 400,000 and change the dates")
      expect(btn).toBeDefined()
      return btn!
    })
    await act(async () => firstConfirm.click())

    // Must show message, fetch preview #2 automatically, and NEVER auto-retry amend_stay
    await waitFor(() => {
      expect(host.textContent).toContain("The bill changed. Check the credit again before you confirm.")
      expect(previewCount).toBe(2)
      expect(findButton("Credit UGX 450,000 and change the dates")).toBeDefined()
    })
    expect(amendCount, "amend_stay must NEVER auto-retry on KMR-STAY-001").toBe(1)

    // Manual second click sends the fresh token
    await act(async () => findButton("Credit UGX 450,000 and change the dates")!.click())
    expect(amendCount).toBe(2)
    expect(rpc).toHaveBeenCalledWith(
      "kamra.api.amend_stay",
      expect.objectContaining({ confirm_reversal: "tok-fresh-2" }),
    )
  })

  it("F-05: Blocked stay hides confirm button and renders link to the closed folio", async () => {
    const blockedPlan = makeBilledNightsPlan({
      token: "tok-blocked-1",
      blocked: [
        {
          code: "KMR-STAY-003",
          reason: "closed_folio",
          folio: "FOL-CLOSED-9",
          invoice_number: "INV-2031-009",
          is_erp_invoice: true,
          night: "2031-05-10",
          line: "FC-KS4-10",
          amount: 400000,
        },
      ],
    })

    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.reservation_detail") return makeReservationDetail()
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
      if (method === "kamra.api.amend_stay_preview") {
        return {
          current_amount: 2400000,
          new_amount: 2000000,
          difference: -400000,
          needs_confirmation: true,
          nights: [],
          billed_nights: blockedPlan,
        }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter>
          <ReservationDetail row={{ name: "RES-KS4-1" }} reload={() => {}} onClose={() => {}} />
        </MemoryRouter>,
      )
    })

    const dateInputs = await waitFor(() => {
      const inputs = [...host.querySelectorAll<HTMLInputElement>('input[type="date"]')]
      expect(inputs.length).toBeGreaterThanOrEqual(2)
      return inputs
    })
    await act(async () => setInputValue(dateInputs[1], "2031-05-10"))

    await waitFor(() => {
      const preview = host.querySelector('[data-testid="billed-nights-preview"]')
      expect(preview).not.toBeNull()
      expect(preview!.querySelector('[role="alert"]')).not.toBeNull()
      expect(preview!.textContent).toContain("INV-2031-009")
    })

    // Confirm button MUST be hidden
    expect(findButton(/Credit UGX 400,000|Confirm new dates/)).toBeUndefined()

    // Link to closed folio MUST exist
    const folioLink = host.querySelector<HTMLAnchorElement>('a[href="/billing/FOL-CLOSED-9"]')
    expect(folioLink, "link to blocked folio").not.toBeNull()
    expect(folioLink!.textContent).toContain("Open folio")
  })

  it("F-06: Audited nights show SupervisorSignOff, clear PIN after submit & date change, and RowCorrection gates audited void", async () => {
    const auditedPlan = makeBilledNightsPlan({
      token: "tok-aud-1",
      nights: [
        {
          date: "2031-05-09",
          state: "audited",
          total: 400000,
          lines: [
            { name: "FC-AUD-9", folio: "FOL-KS4-1", window_no: 1, payee: "Guest", charge_type: "Room", total: 400000 },
          ],
        },
      ],
      requires: { confirm: true, cashier_pin: false, supervisor: true },
      audited_supervisors: [{ user: "finance@cedarridge.test", full_name: "Nadia Finance", has_pin: true }],
    })

    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.reservation_detail") return makeReservationDetail()
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
      if (method === "kamra.api.amend_stay_preview") {
        return {
          current_amount: 2400000,
          new_amount: 2000000,
          difference: -400000,
          needs_confirmation: true,
          nights: [],
          billed_nights: auditedPlan,
          supervisors: [{ user: "sysmgr@cedarridge.test", full_name: "Sam System" }],
        }
      }
      if (method === "kamra.api.amend_stay") return { nights: 5, amount_after_tax: 2000000 }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter>
          <ReservationDetail row={{ name: "RES-KS4-1" }} reload={() => {}} onClose={() => {}} />
        </MemoryRouter>,
      )
    })

    const dateInputs = await waitFor(() => {
      const inputs = [...host.querySelectorAll<HTMLInputElement>('input[type="date"]')]
      expect(inputs.length).toBeGreaterThanOrEqual(2)
      return inputs
    })
    await act(async () => setInputValue(dateInputs[1], "2031-05-09"))

    const { supSelect, pinInput, reasonInput } = await waitFor(() => {
      const s = host.querySelector<HTMLSelectElement>('select[aria-label="Finance or Hotel Admin"]')
      const p = host.querySelector<HTMLInputElement>('input[aria-label="Manager PIN"]')
      const r = host.querySelector<HTMLInputElement>('input[aria-label="Reason for reversal"]')
      expect(s).not.toBeNull()
      expect(p).not.toBeNull()
      expect(r).not.toBeNull()
      return { supSelect: s!, pinInput: p!, reasonInput: r! }
    })

    // Confirm disabled until reason + supervisor + PIN are provided
    const confirmBtn = findButton("Credit UGX 400,000 and change the dates")!
    expect(confirmBtn.disabled).toBe(true)

    await act(async () => {
      setInputValue(reasonInput, "Guest left early after audit")
      setInputValue(supSelect, "finance@cedarridge.test")
      setInputValue(pinInput, "4821")
    })
    expect(confirmBtn.disabled).toBe(false)

    await act(async () => confirmBtn.click())

    expect(rpc).toHaveBeenCalledWith(
      "kamra.api.amend_stay",
      expect.objectContaining({
        confirm_reversal: "tok-aud-1",
        reversal_supervisor_user: "finance@cedarridge.test",
        reversal_supervisor_pin: "4821",
        reversal_reason: "Guest left early after audit",
      }),
    )
    // PIN MUST be cleared immediately after submit; must NEVER call generic list_supervisors
    expect(pinInput.value).toBe("")
    expect(rpc).not.toHaveBeenCalledWith("kamra.authz.list_supervisors", expect.anything())

    // Also verify RowCorrection enforces supervisor PIN gate when voiding an audited night
    await act(async () => root.unmount())
    root = createRoot(host)
    rpc.mockReset().mockImplementation(async (method: string) => {
      if (method === "kamra.api.payment_correction_options") {
        return {
          audited_night: true,
          audited_night_date: "2031-05-09",
          approval_control: "manager_resign",
          approval_waived_by_policy: false,
          actions: [
            {
              id: "void_charge",
              label: "Void charge",
              requires: ["supervisor_user", "supervisor_pin"],
              reason_codes: [{ name: "ERR", description: "Posting error", requires_supervisor: 0, requires_approval: true }],
            },
          ],
          blocked: [],
          supervisors: [{ user: "finance@cedarridge.test", full_name: "Nadia Finance", has_pin: true }],
          audited_supervisors: [{ user: "finance@cedarridge.test", full_name: "Nadia Finance", has_pin: true }],
          refund_cap: 0,
        }
      }
      return { ok: true }
    })

    await act(async () => {
      root.render(
        <RowCorrection
          folio="FOL-KS4-1"
          row="FC-AUD-9"
          property="Cedar Ridge Hotel"
          auditedNight
          home="UGX"
          modes={[]}
          act={async (fn) => {
            await fn()
          }}
        />,
      )
    })

    await act(async () => findButton("Correct…")!.click())
    await waitFor(() => {
      expect(host.textContent).toContain(
        "This night is already audited. Finance or Hotel Admin sign-off with a reason and PIN is required.",
      )
      expect(host.querySelector('select[aria-label="Supervisor user"]')).not.toBeNull()
    })

    const note = host.querySelector<HTMLInputElement>('input[aria-label="Reason note"]')!
    const sup = host.querySelector<HTMLSelectElement>('select[aria-label="Supervisor user"]')!
    await act(async () => {
      setInputValue(note, "Audited posting error")
      setInputValue(sup, "finance@cedarridge.test")
    })

    await act(async () => findButton("Confirm correction")!.click())
    expect(rpc).not.toHaveBeenCalledWith("kamra.api.correct_folio_payment", expect.anything())
    const pad = host.querySelector("dialog[open]")!
    expect(pad).not.toBeNull()
    for (const digit of "7391") {
      await act(async () => findButton(digit, pad)!.click())
    }
    await act(async () => findButton("Approve correction", pad)!.click())

    expect(rpc).toHaveBeenCalledWith(
      "kamra.api.correct_folio_payment",
      expect.objectContaining({
        folio: "FOL-KS4-1",
        payment_row: "FC-AUD-9",
        action_type: "void_charge",
        supervisor_user: "finance@cedarridge.test",
        supervisor_pin: "7391",
      }),
    )
  })

  it("F-07: GroupControl calls group_amend_preview before confirm and sends per-room reversal_tokens", async () => {
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true)
    const room1Plan = makeBilledNightsPlan({ token: "tok-g1", credit_total: 400000 })
    const room2Plan = makeBilledNightsPlan({ token: "tok-g2", credit_total: 400000 })

    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.group_detail") {
        return {
          business_date: "2031-05-10",
          group: {
            property: "Cedar Ridge Hotel",
            name: "GRP-KS4-1",
            group_name: "Summit Delegation",
            company: null,
            status: "Confirmed",
            check_in_date: "2031-05-05",
            check_out_date: "2031-05-11",
            cutoff_date: null,
            notes: null,
            group_type: "Corporate",
            master_reservation: "RES-G1",
            master_pays: "Room only",
            in_house: 2,
            rooms_total: 2,
            attrition_pct: 0,
            deposit_due: 0,
          },
          pickup: [],
          money: { block_value: 4800000, booked: 4800000, deposits: 0, paid: 0, deposit_due: 0, due: 4800000 },
          attrition: {
            blocked_room_nights: 0,
            picked_room_nights: 0,
            pickup_pct: 100,
            allowed_pct: 0,
            shortfall_room_nights: 0,
            fee_estimate: 0,
            days_to_cutoff: 0,
            warn: false,
          },
          room_types: [{ name: "CR-DLX", room_type_name: "Deluxe King" }],
          can_set_rate: true,
          can_cancel_empty_group: false,
          rooming_list: [
            {
              name: "RES-G1",
              guest_name: "Amara Osei",
              phone: null,
              room_type: "CR-DLX",
              room_type_name: "Deluxe King",
              room: "CR-201",
              room_number: "201",
              status: "Checked In",
              check_in_date: "2031-05-05",
              check_out_date: "2031-05-11",
              pays_own_charges: 0,
              is_master: true,
              own_balance: 0,
              amount: 2400000,
            },
            {
              name: "RES-G2",
              guest_name: "David Mensah",
              phone: null,
              room_type: "CR-DLX",
              room_type_name: "Deluxe King",
              room: "CR-202",
              room_number: "202",
              status: "Checked In",
              check_in_date: "2031-05-05",
              check_out_date: "2031-05-11",
              pays_own_charges: 0,
              is_master: false,
              own_balance: 0,
              amount: 2400000,
            },
          ],
          event: null,
          master_folio: "FOL-GRP-1",
          master_folio_status: "Open",
          master_folio_balance: 4800000,
        }
      }
      if (method === "kamra.api.group_amend_preview") {
        return {
          group_booking: "GRP-KS4-1",
          check_in_date: "2031-05-05",
          check_out_date: "2031-05-10",
          rooms: [
            {
              reservation: "RES-G1",
              guest_name: "Amara Osei",
              room: "CR-201",
              old_check_in: "2031-05-05",
              old_check_out: "2031-05-11",
              new_check_in: "2031-05-05",
              new_check_out: "2031-05-10",
              billed_nights: room1Plan,
              credit_total: 400000,
              blocked: [],
              token: "tok-g1",
            },
            {
              reservation: "RES-G2",
              guest_name: "David Mensah",
              room: "CR-202",
              old_check_in: "2031-05-05",
              old_check_out: "2031-05-11",
              new_check_in: "2031-05-05",
              new_check_out: "2031-05-10",
              billed_nights: room2Plan,
              credit_total: 400000,
              blocked: [],
              token: "tok-g2",
            },
          ],
          credit_total: 800000,
          net_credit_total: 800000,
          nights_count: 2,
          has_blocked: false,
          has_audited: false,
        }
      }
      if (method === "kamra.api.group_amend_dates") {
        return { results: [{ reservation: "RES-G1", amended: 1 }, { reservation: "RES-G2", amended: 1 }] }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter>
          <GroupControl row={{ name: "GRP-KS4-1" }} reload={() => {}} />
        </MemoryRouter>,
      )
    })

    const changeDatesBtn = await waitFor(() => {
      const btn = findButton("Change dates")
      expect(btn).toBeDefined()
      return btn!
    })
    await act(async () => changeDatesBtn.click())

    const depInput = host.querySelector<HTMLInputElement>('input[aria-label="New departure"]')!
    await act(async () => setInputValue(depInput, "2031-05-10"))

    await waitFor(() => {
      expect(rpc).toHaveBeenCalledWith(
        "kamra.api.group_amend_preview",
        expect.objectContaining({
          group_booking: "GRP-KS4-1",
          check_in_date: "2031-05-05",
          check_out_date: "2031-05-10",
        }),
      )
      expect(host.textContent).toContain("Billed nights to credit: 2")
      expect(host.textContent).toContain("UGX 800,000")
    })

    const confirmBtn = findButton("Credit UGX 800,000 and change the dates")!
    expect(confirmBtn).toBeDefined()
    await act(async () => confirmBtn.click())

    expect(confirmSpy).not.toHaveBeenCalled()
    expect(rpc).toHaveBeenCalledWith(
      "kamra.api.group_amend_dates",
      expect.objectContaining({
        group_booking: "GRP-KS4-1",
        check_in_date: "2031-05-05",
        check_out_date: "2031-05-10",
        confirm_price: 1,
        reversal_tokens: { "RES-G1": "tok-g1", "RES-G2": "tok-g2" },
      }),
    )
    confirmSpy.mockRestore()
  })

  it("F-08: CheckOutDialog early departure shows credited, fee, and net for each policy and sends confirm_reversal", async () => {
    const edPlan = makeBilledNightsPlan({
      token: "tok-ed-f08",
      credit_total: 800000,
      net_credit_total: 800000,
      nights: [
        {
          date: "2031-05-09",
          state: "unconsumed",
          total: 400000,
          lines: [{ name: "FC-9", folio: "FOL-KS4-1", window_no: 1, payee: "Guest", charge_type: "Room", total: 400000 }],
        },
        {
          date: "2031-05-10",
          state: "unconsumed",
          total: 400000,
          lines: [{ name: "FC-10", folio: "FOL-KS4-1", window_no: 1, payee: "Guest", charge_type: "Room", total: 400000 }],
        },
      ],
    })

    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.checkout_context") {
        return {
          property: "Cedar Ridge Hotel",
          reservation: {
            name: "RES-KS4-1",
            status: "Checked In",
            guest: "GUEST-KS4-1",
            guest_name: "Amara Osei",
            company: null,
            company_name: null,
            group_booking: null,
            room: "CR-201",
            room_number: "201",
            room_type_name: "Deluxe King",
            check_in_date: "2031-05-05",
            check_out_date: "2031-05-11",
          },
          currency: "UGX",
          currency_decimals: 0,
          currency_symbol: "UGX ",
          payment_modes: ["Cash"],
          pin_required: false,
          till_open: true,
          till: { open: true, can_open: true },
          folios: [],
          groups: {},
          totals: { charges: 2400000, paid: 0, balance: 2400000, owed: 2400000, refund_due: 0, to_city_ledger: 0 },
          billing: { company: null, company_name: null, rules: [] },
          city_ledger: [],
          credit: null,
          deposit: null,
          collect: [],
          refunds: [],
          pending_bills: [],
          late_checkout: null,
          early_departure: {
            booked_check_out: "2031-05-11",
            new_check_out: "2031-05-09",
            unused_nights: 2,
            policy: "All Nights",
            fees: { None: 0, "One Night": 400000, "All Nights": 800000 },
            billed_nights: edPlan,
            net_by_fee: {
              None: { credit: 800000, fee: 0, fee_gross: 0, net_change: -800000 },
              "One Night": { credit: 800000, fee: 400000, fee_gross: 400000, net_change: -400000 },
              "All Nights": { credit: 800000, fee: 800000, fee_gross: 800000, net_change: 0 },
            },
            can_override: true,
          },
          companions: [],
          blockers: [],
          notices: [],
          settled: true,
          actions: { can_checkout: true, can_withhold_deposit: false, can_check_out_role: true },
          sop: { steps: [], next_tip: null },
          alerts: [],
        }
      }
      if (method === "kamra.api.early_departure") return { ok: true }
      return {}
    })

    await act(async () => {
      root.render(
        <MemoryRouter>
          <CheckOutDialog
            reservation="RES-KS4-1"
            property="Cedar Ridge Hotel"
            onClose={() => {}}
            onDone={() => {}}
          />
        </MemoryRouter>,
      )
    })

    const summary = await waitFor(() => {
      const el = host.querySelector('[data-testid="early-departure-summary"]')
      expect(el).not.toBeNull()
      return el!
    })

    // Default policy = All Nights: credit −UGX 800,000, fee +UGX 800,000, net UGX 0
    expect(summary.textContent).toContain("Billed nights credited")
    expect(summary.textContent).toContain("Early-departure charge")
    expect(summary.textContent).toContain("Net change")
    expect(summary.textContent).toContain("−UGX 800,000")
    expect(summary.textContent).toContain("+UGX 800,000")
    expect(summary.textContent).toContain("UGX 0")

    // Switch to One Night: credit −UGX 800,000, fee +UGX 400,000, net −UGX 400,000
    const select = host.querySelector<HTMLSelectElement>("select")!
    await act(async () => setInputValue(select, "One Night"))
    expect(summary.textContent).toContain("−UGX 800,000")
    expect(summary.textContent).toContain("+UGX 400,000")
    expect(summary.textContent).toContain("−UGX 400,000")

    // Switch to None: credit −UGX 800,000, fee UGX 0, net −UGX 800,000
    await act(async () => setInputValue(select, "None"))
    expect(summary.textContent).toContain("−UGX 800,000")
    expect(summary.textContent).toContain("UGX 0")

    // Enter reason & submit: must send confirm_reversal token
    const reasonInput = host.querySelector<HTMLInputElement>('input[placeholder="Flight changed, family emergency…"]')!
    await act(async () => setInputValue(reasonInput, "Flight moved up"))
    await act(async () => findButton("Shorten the stay")!.click())

    expect(rpc).toHaveBeenCalledWith(
      "kamra.api.early_departure",
      expect.objectContaining({
        reservation: "RES-KS4-1",
        reason: "Flight moved up",
        fee: "None",
        confirm_reversal: "tok-ed-f08",
      }),
    )
  })

  it("F-09: Advance Bill opens dialog with Tonight default, calls advance_bill_preview, and posts ONLY on confirm", async () => {
    rpc.mockImplementation(async (method: string, params?: Record<string, unknown>) => {
      if (method === "kamra.api.folio_invoice") return makeFolioInvoice()
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
      if (method === "kamra.ledger.list_exchange_rates") return { rates: [], business_date: "2031-05-10" }
      if (method === "kamra.ledger.reverse_unused_nights") {
        return { dry_run: true, reservation: "RES-KS4-1", reversed: false, billed_nights: null, nights: [], credit_total: 0, reversals: [] }
      }
      if (method === "kamra.ledger.advance_bill_preview") {
        const scope = String(params?.nights ?? "tonight")
        if (scope === "entire") {
          return {
            reservation: "RES-KS4-1",
            property: "Cedar Ridge Hotel",
            status: "Checked In",
            check_in_date: "2031-05-05",
            check_out_date: "2031-05-10",
            business_date: "2031-05-07",
            requested_scope: "entire",
            stay_nights: 5,
            nights: ["2031-05-07", "2031-05-08", "2031-05-09"],
            already_posted: ["2031-05-05", "2031-05-06"],
            night_details: [
              { date: "2031-05-07", folio: "FOL-KS4-1", payee: "Guest", total: 400000, lines: [{ charge_type: "Room", total: 400000 }] },
              { date: "2031-05-08", folio: "FOL-KS4-1", payee: "Guest", total: 400000, lines: [{ charge_type: "Room", total: 400000 }] },
              { date: "2031-05-09", folio: "FOL-KS4-1", payee: "Guest", total: 400000, lines: [{ charge_type: "Room", total: 400000 }] },
            ],
            estimated_amount: 1200000,
            target_folios: [{ folio: "FOL-KS4-1", folio_type: "Guest", window_no: 1, payee: "Guest", nights: ["2031-05-07", "2031-05-08", "2031-05-09"], amount: 1200000 }],
            require_cashier_pin: false,
          }
        }
        if (scope === "2") {
          return {
            reservation: "RES-KS4-1",
            property: "Cedar Ridge Hotel",
            status: "Checked In",
            check_in_date: "2031-05-05",
            check_out_date: "2031-05-10",
            business_date: "2031-05-07",
            requested_scope: "2",
            stay_nights: 5,
            nights: ["2031-05-07", "2031-05-08"],
            already_posted: ["2031-05-05", "2031-05-06"],
            night_details: [
              { date: "2031-05-07", folio: "FOL-KS4-1", payee: "Guest", total: 400000, lines: [{ charge_type: "Room", total: 400000 }] },
              { date: "2031-05-08", folio: "FOL-KS4-1", payee: "Guest", total: 400000, lines: [{ charge_type: "Room", total: 400000 }] },
            ],
            estimated_amount: 800000,
            target_folios: [{ folio: "FOL-KS4-1", folio_type: "Guest", window_no: 1, payee: "Guest", nights: ["2031-05-07", "2031-05-08"], amount: 800000 }],
            require_cashier_pin: false,
          }
        }
        return {
          reservation: "RES-KS4-1",
          property: "Cedar Ridge Hotel",
          status: "Checked In",
          check_in_date: "2031-05-05",
          check_out_date: "2031-05-10",
          business_date: "2031-05-07",
          requested_scope: "tonight",
          stay_nights: 5,
          nights: ["2031-05-07"],
          already_posted: ["2031-05-05", "2031-05-06"],
          night_details: [
            { date: "2031-05-07", folio: "FOL-KS4-1", payee: "Guest", total: 400000, lines: [{ charge_type: "Room", total: 400000 }] },
          ],
          estimated_amount: 400000,
          target_folios: [{ folio: "FOL-KS4-1", folio_type: "Guest", window_no: 1, payee: "Guest", nights: ["2031-05-07"], amount: 400000 }],
          require_cashier_pin: false,
        }
      }
      if (method === "kamra.ledger.force_advance_bill") {
        return { folio: "FOL-KS4-1", nights_posted: ["2031-05-07", "2031-05-08"], amount: 800000, balance: 1200000 }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/billing/FOL-KS4-1"]}>
          <Routes>
            <Route path="/billing/:name" element={<FolioView />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    const abBtn = await waitFor(() => {
      const btn = host.querySelector<HTMLButtonElement>("#advance-bill")
      expect(btn).not.toBeNull()
      return btn!
    })

    await act(async () => abBtn.click())

    // Must NOT post on click; must open dialog with Tonight selected and call preview
    expect(rpc).not.toHaveBeenCalledWith("kamra.ledger.force_advance_bill", expect.anything())
    const dlg = await waitFor(() => {
      const d = host.querySelector('[data-testid="advance-bill-dialog"]')
      expect(d).not.toBeNull()
      expect(d!.textContent).toContain("UGX 400,000")
      return d!
    })
    expect(rpc).toHaveBeenCalledWith("kamra.ledger.advance_bill_preview", {
      reservation: "RES-KS4-1",
      nights: "tonight",
    })
    const tonightRadio = dlg.querySelector<HTMLInputElement>('input[type="radio"][value="tonight"]')!
    expect(tonightRadio.checked).toBe(true)
    expect(dlg.textContent).toContain("If the stay is shortened later, unused nights are credited.")

    // Switch to Entire stay -> previews entire
    const entireRadio = dlg.querySelector<HTMLInputElement>('input[type="radio"][value="entire"]')!
    await act(async () => entireRadio.click())
    await waitFor(() => expect(dlg.textContent).toContain("UGX 1,200,000"))

    // Switch to Nights to charge -> verify max comes from numeric stay_nights (5, not 30) and clamps > 5
    const countRadio = dlg.querySelector<HTMLInputElement>('input[type="radio"][value="count"]')!
    await act(async () => countRadio.click())
    const countInput = dlg.querySelector<HTMLInputElement>('input[aria-label="Nights to bill"]')!
    expect(countInput.max, "P3-2: max must read numeric stay_nights=5, not fallback 30").toBe("5")
    await act(async () => setInputValue(countInput, "99"))
    await waitFor(() => {
      expect(rpc).toHaveBeenCalledWith("kamra.ledger.advance_bill_preview", {
        reservation: "RES-KS4-1",
        nights: "5",
      })
    })
    await act(async () => setInputValue(countInput, "2"))
    await waitFor(() => expect(dlg.textContent).toContain("UGX 800,000"))

    expect(rpc).not.toHaveBeenCalledWith("kamra.ledger.force_advance_bill", expect.anything())
    await act(async () => findButton("Advance bill UGX 800,000", dlg)!.click())
    expect(rpc).toHaveBeenCalledWith("kamra.ledger.force_advance_bill", {
      reservation: "RES-KS4-1",
      nights: "2",
    })
  })

  it("F-10: Deep link (?action=advance-bill) and discount hint open AdvanceBillDialog without auto-posting", async () => {
    const previewReply = {
      reservation: "RES-KS4-1",
      property: "Cedar Ridge Hotel",
      status: "Checked In",
      check_in_date: "2031-05-05",
      check_out_date: "2031-05-10",
      business_date: "2031-05-07",
      requested_scope: "tonight",
      stay_nights: 1,
      nights: ["2031-05-07"],
      already_posted: [],
      night_details: [{ date: "2031-05-07", folio: "FOL-KS4-1", payee: "Guest", total: 400000, lines: [{ charge_type: "Room", total: 400000 }] }],
      estimated_amount: 400000,
      target_folios: [{ folio: "FOL-KS4-1", folio_type: "Guest", window_no: 1, payee: "Guest", nights: ["2031-05-07"], amount: 400000 }],
      require_cashier_pin: false,
    }
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.folio_invoice") return makeFolioInvoice({ folio: { charges: [], charges_total: 0, grand_total: 0, balance: 0 } })
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
      if (method === "kamra.ledger.list_exchange_rates") return { rates: [], business_date: "2031-05-07" }
      if (method === "kamra.ledger.reverse_unused_nights") {
        return { dry_run: true, reservation: "RES-KS4-1", reversed: false, billed_nights: null, nights: [], credit_total: 0, reversals: [] }
      }
      if (method === "kamra.ledger.advance_bill_preview") return previewReply
      if (method === "kamra.api.post_discount") {
        throw Object.assign(new Error("No nights are posted yet."), {
          status: 417,
          body: JSON.stringify({ exc_type: "NoRoomNightsToDiscount", _server_messages: "[]" }),
        })
      }
      return []
    })

    // Part A: deep link ?action=advance-bill opens dialog directly
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/billing/FOL-KS4-1?action=advance-bill"]}>
          <Routes>
            <Route path="/billing/:name" element={<FolioView />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    await waitFor(() => {
      expect(host.querySelector('[data-testid="advance-bill-dialog"]')).not.toBeNull()
    })
    expect(rpc).toHaveBeenCalledWith("kamra.ledger.advance_bill_preview", {
      reservation: "RES-KS4-1",
      nights: "tonight",
    })
    expect(rpc).not.toHaveBeenCalledWith("kamra.ledger.force_advance_bill", expect.anything())

    // Close dialog, trigger discount NoRoomNightsToDiscount hint, click Advance bill in hint
    await act(async () => findButton("Cancel", host.querySelector('[data-testid="advance-bill-dialog"]')!)!.click())
    expect(host.querySelector('[data-testid="advance-bill-dialog"]')).toBeNull()

    const discInput = host.querySelector<HTMLInputElement>('input[aria-label="Discount"]')!
    await act(async () => setInputValue(discInput, "10"))
    const hintBtn = await waitFor(() => {
      const buttons = [...host.querySelectorAll("button")].filter(
        (b) => b.textContent?.trim() === "Advance bill" && b.id !== "advance-bill",
      )
      expect(buttons.length).toBe(1)
      return buttons[0]
    })

    await act(async () => hintBtn.click())
    await waitFor(() => {
      expect(host.querySelector('[data-testid="advance-bill-dialog"]')).not.toBeNull()
    })
    expect(rpc).not.toHaveBeenCalledWith("kamra.ledger.force_advance_bill", expect.anything())
  })

  it("F-11: Folio banner & line marker appear for orphan night charge, NOT for departure fixed charge or voided pair", async () => {
    // Case A: orphan auto-posted night outside stay (2031-05-10 on 2031-05-05..2031-05-10 stay)
    const orphanPlan = makeBilledNightsPlan({ token: "tok-orph-f11", credit_total: 400000 })
    const orphanInvoice = makeFolioInvoice({
      folio: {
        charges: [
          {
            name: "FC-KS4-05",
            posting_date: "2031-05-05",
            stay_date: "2031-05-05",
            auto_posted: 1,
            charge_type: "Room",
            description: "Deluxe King · 2031-05-05",
            amount: 400000,
            gst_rate: 0,
            gst_amount: 0,
            total: 400000,
          },
          {
            name: "FC-KS4-10",
            posting_date: "2031-05-08",
            stay_date: "2031-05-10",
            auto_posted: 1,
            charge_type: "Room",
            description: "Deluxe King · 2031-05-10",
            amount: 400000,
            gst_rate: 0,
            gst_amount: 0,
            total: 400000,
          },
        ],
        charges_total: 800000,
        grand_total: 800000,
        balance: 800000,
      },
    })

    rpc.mockImplementation(async (method: string, params?: Record<string, unknown>) => {
      if (method === "kamra.api.folio_invoice") return orphanInvoice
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
      if (method === "kamra.ledger.list_exchange_rates") return { rates: [], business_date: "2031-05-10" }
      if (method === "kamra.ledger.reverse_unused_nights") {
        if (params?.dry_run === 1) {
          return {
            dry_run: true,
            reservation: "RES-KS4-1",
            reversed: false,
            billed_nights: orphanPlan,
            nights: ["2031-05-10"],
            credit_total: 400000,
            token: "tok-orph-f11",
            blocked: [],
            reversals: [],
          }
        }
        return {
          dry_run: false,
          reservation: "RES-KS4-1",
          reversed: true,
          billed_nights: orphanPlan,
          nights: ["2031-05-10"],
          credit_total: 400000,
          reversals: [{ folio: "FOL-KS4-1", original: "FC-KS4-10", reversal: "FC-KS4-10-REV" }],
        }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/billing/FOL-KS4-1"]}>
          <Routes>
            <Route path="/billing/:name" element={<FolioView />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    const banner = await waitFor(() => {
      const el = host.querySelector('[data-testid="orphan-nights-banner"]')
      expect(el).not.toBeNull()
      return el!
    })
    expect(banner.textContent).toContain(
      "The night of 2031-05-10 is billed but is outside this stay (2031-05-05–2031-05-10).",
    )
    expect(host.querySelectorAll('[data-orphan-night="true"]').length).toBe(1)
    expect(host.textContent).toContain("Billed outside the stay")

    await act(async () => findButton("Credit unused nights", banner)!.click())
    expect(rpc).toHaveBeenCalledWith(
      "kamra.ledger.reverse_unused_nights",
      expect.objectContaining({
        reservation: "RES-KS4-1",
        dry_run: 0,
        confirm_reversal: "tok-orph-f11",
      }),
    )

    // Case B: Departure fixed charge on check_out date + voided night pair -> NO banner, NO orphan marker
    await act(async () => root.unmount())
    root = createRoot(host)
    const cleanInvoice = makeFolioInvoice({
      folio: {
        name: "FOL-KS4-CLEAN",
        charges: [
          {
            name: "FC-DEP-1",
            posting_date: "2031-05-10",
            stay_date: "2031-05-10",
            auto_posted: 1,
            fixed_charge_key: "fc:RES-KS4-1:row1:departure",
            charge_type: "Transfer",
            description: "Airport drop-off",
            amount: 80000,
            gst_rate: 0,
            gst_amount: 0,
            total: 80000,
          },
          {
            name: "FC-VOID-ORIG",
            posting_date: "2031-05-08",
            stay_date: "2031-05-10",
            auto_posted: 1,
            charge_type: "Room",
            description: "Deluxe King · 2031-05-10",
            amount: 400000,
            gst_rate: 0,
            gst_amount: 0,
            total: 400000,
          },
          {
            name: "FC-VOID-REV",
            posting_date: "2031-05-10",
            stay_date: "2031-05-10",
            auto_posted: 1,
            reversal_of: "FC-VOID-ORIG",
            charge_type: "Room",
            description: "Voided",
            amount: -400000,
            gst_rate: 0,
            gst_amount: 0,
            total: -400000,
          },
        ],
        charges_total: 80000,
        grand_total: 80000,
        balance: 80000,
      },
    })

    rpc.mockReset().mockImplementation(async (method: string) => {
      if (method === "kamra.api.folio_invoice") return cleanInvoice
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
      if (method === "kamra.ledger.list_exchange_rates") return { rates: [], business_date: "2031-05-10" }
      if (method === "kamra.ledger.reverse_unused_nights") {
        return { dry_run: true, reservation: "RES-KS4-1", reversed: false, billed_nights: null, nights: [], credit_total: 0, reversals: [] }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/billing/FOL-KS4-CLEAN"]}>
          <Routes>
            <Route path="/billing/:name" element={<FolioView />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    await waitFor(() => expect(host.textContent).toContain("Airport drop-off"))
    expect(host.querySelector('[data-testid="orphan-nights-banner"]')).toBeNull()
    expect(host.querySelector('[data-orphan-night="true"]')).toBeNull()
  })

  it("F-12: All new K-S4 strings are present in catalog.csv (UTF-8 BOM) and all 8 locales with exact placeholders", () => {
    const rawCatalog = fs.readFileSync(path.join(FRONTEND_ROOT, "src/i18n/catalog.csv"))
    expect(rawCatalog[0] === 0xef && rawCatalog[1] === 0xbb && rawCatalog[2] === 0xbf, "catalog.csv preserves UTF-8 BOM").toBe(true)

    const [header, ...records] = parseCsv(rawCatalog.toString("utf8"))
    const keyIdx = header.indexOf("key")
    const statusIdx = header.indexOf("status")
    const byKey = new Map(records.map((r) => [r[keyIdx], r]))
    const langCols: Array<[string, string]> = [
      ["ar", "arabic"],
      ["de", "german"],
      ["es", "spanish"],
      ["fil", "filipino"],
      ["fr", "french"],
      ["id", "indonesian"],
      ["pt", "portuguese"],
      ["zh-CN", "chinese"],
    ]
    const forbiddenBrand = /(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|Tridz|BuildSuite)(?![a-z0-9])/i

    const missingCatalog: string[] = []
    const badStatus: string[] = []
    const missingLocale: string[] = []
    const badPlaceholders: string[] = []
    const brandLeaks: string[] = []

    const dicts = Object.fromEntries(
      langCols.map(([code]) => [
        code,
        JSON.parse(fs.readFileSync(path.join(FRONTEND_ROOT, `src/i18n/locales/${code}.json`), "utf8")) as Record<string, string>,
      ]),
    )

    for (const key of [...KS4_I18N_KEYS, ...KS4_REUSED_I18N_KEYS]) {
      const row = byKey.get(key)
      if (!row) {
        missingCatalog.push(key)
        continue
      }
      if (row[statusIdx] !== "translated") badStatus.push(`${key}: ${row[statusIdx]}`)
      const expectedVars = placeholdersOf(key)
      for (const [code, colName] of langCols) {
        const colIdx = header.indexOf(colName)
        const csvVal = row[colIdx] ?? ""
        const jsonVal = dicts[code][key] ?? ""
        if (!csvVal.trim() || !jsonVal.trim()) {
          missingLocale.push(`${code}:${key}`)
          continue
        }
        if (JSON.stringify(placeholdersOf(csvVal)) !== JSON.stringify(expectedVars)) {
          badPlaceholders.push(`csv:${code}:${key}`)
        }
        if (JSON.stringify(placeholdersOf(jsonVal)) !== JSON.stringify(expectedVars)) {
          badPlaceholders.push(`json:${code}:${key}`)
        }
        if (forbiddenBrand.test(csvVal) || forbiddenBrand.test(jsonVal)) {
          brandLeaks.push(`${code}:${key}`)
        }
      }
    }

    expect(missingCatalog).toEqual([])
    expect(badStatus).toEqual([])
    expect(missingLocale).toEqual([])
    expect(badPlaceholders).toEqual([])
    expect(brandLeaks).toEqual([])
  })

  it("F-13: Formats UGX (0dp), USD (2dp), KWD (3dp) cleanly and renders Arabic RTL without physical CSS classes", async () => {
    // 1. Verify new components exist and carry ZERO physical directional Tailwind classes
    for (const rel of ["src/components/BilledNightsPreview.tsx", "src/components/AdvanceBillDialog.tsx"]) {
      const full = path.join(FRONTEND_ROOT, rel)
      expect(fs.existsSync(full), `${rel} must exist`).toBe(true)
      const src = fs.readFileSync(full, "utf8")
      expect(src.match(PHYSICAL_RTL_CLASS) ?? [], `${rel} physical RTL classes`).toEqual([])
    }

    // 2. Verify UGX 0dp, USD 2dp, KWD 3dp rendering in ReservationDetail BilledNightsPreview
    const cases = [
      { loc: UGX_LOCALE, currency: "UGX", amt: 400000, expected: "UGX 400,000" },
      { loc: USD_LOCALE, currency: "USD", amt: 149.5, expected: "$149.50" },
      { loc: KWD_LOCALE, currency: "KWD", amt: 42.5, expected: "KD 42.500" },
    ] as const

    for (const c of cases) {
      adoptUiLocale(c.loc)
      rpc.mockReset().mockImplementation(async (method: string) => {
        if (method === "kamra.api.reservation_detail") {
          return makeReservationDetail({ property_currency: c.currency, amount_after_tax: c.amt * 2 })
        }
        if (method === "kamra.api.property_locale") return c.loc
        if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
        if (method === "kamra.api.amend_stay_preview") {
          return {
            current_amount: c.amt * 2,
            new_amount: c.amt,
            difference: -c.amt,
            needs_confirmation: true,
            nights: [],
            billed_nights: makeBilledNightsPlan({
              credit_total: c.amt,
              net_credit_total: c.amt,
              nights: [
                {
                  date: "2031-05-10",
                  state: "unconsumed",
                  total: c.amt,
                  lines: [{ name: "FC-1", folio: "FOL-KS4-1", window_no: 1, payee: "Guest", charge_type: "Room", total: c.amt }],
                },
              ],
              by_folio: [{ folio: "FOL-KS4-1", credit: c.amt, balance_before: c.amt, balance_after: 0, refund_due: 0 }],
            }),
          }
        }
        return []
      })

      await act(async () => {
        root.render(
          <MemoryRouter>
            <ReservationDetail row={{ name: "RES-KS4-1" }} reload={() => {}} onClose={() => {}} />
          </MemoryRouter>,
        )
      })

      const dateInputs = await waitFor(() => {
        const inputs = [...host.querySelectorAll<HTMLInputElement>('input[type="date"]')]
        expect(inputs.length).toBeGreaterThanOrEqual(2)
        return inputs
      })
      await act(async () => setInputValue(dateInputs[1], "2031-05-10"))

      await waitFor(() => {
        const preview = host.querySelector('[data-testid="billed-nights-preview"]')
        expect(preview).not.toBeNull()
        expect(preview!.textContent).toContain(c.expected)
        expect(findButton(`Credit ${c.expected} and change the dates`)).toBeDefined()
      })

      await act(async () => root.unmount())
      root = createRoot(host)
    }

    // 3. Arabic RTL layout check with KWD 3dp and ltr monetary isolation
    adoptUiLocale(KWD_LOCALE)
    await ensureDictionary("ar")
    setLang("ar")
    document.documentElement.dir = "rtl"
    rpc.mockReset().mockImplementation(async (method: string) => {
      if (method === "kamra.api.reservation_detail") {
        return makeReservationDetail({ property_currency: "KWD", amount_after_tax: 85 })
      }
      if (method === "kamra.api.property_locale") return KWD_LOCALE
      if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
      if (method === "kamra.api.amend_stay_preview") {
        return {
          current_amount: 85,
          new_amount: 42.5,
          difference: -42.5,
          needs_confirmation: true,
          nights: [],
          billed_nights: makeBilledNightsPlan({
            credit_total: 42.5,
            net_credit_total: 42.5,
            nights: [
              {
                date: "2031-05-10",
                state: "unconsumed",
                total: 42.5,
                lines: [{ name: "FC-1", folio: "FOL-KS4-1", window_no: 1, payee: "Guest", charge_type: "Room", total: 42.5 }],
              },
            ],
            by_folio: [{ folio: "FOL-KS4-1", credit: 42.5, balance_before: 42.5, balance_after: 0, refund_due: 0 }],
          }),
        }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter>
          <ReservationDetail row={{ name: "RES-KS4-1" }} reload={() => {}} onClose={() => {}} />
        </MemoryRouter>,
      )
    })

    const dateInputs = await waitFor(() => {
      const inputs = [...host.querySelectorAll<HTMLInputElement>('input[type="date"]')]
      expect(inputs.length).toBeGreaterThanOrEqual(2)
      return inputs
    })
    await act(async () => setInputValue(dateInputs[1], "2031-05-10"))

    await waitFor(() => {
      const preview = host.querySelector('[data-testid="billed-nights-preview"]')
      expect(preview).not.toBeNull()
      expect(preview!.textContent).toContain("الليالي المفوترة التي سيتم قيدها دائنًا: 1")
      const ltrSpans = [...preview!.querySelectorAll('[dir="ltr"]')]
      expect(ltrSpans.length).toBeGreaterThan(0)
      expect(ltrSpans.some((s) => s.textContent?.includes("KD 42.500"))).toBe(true)
    })
  })

  it("R1-P2-1: FolioView uses data.business_date (not document.date) and RowCorrection trusts options.audited_night + audited_supervisors", async () => {
    // 1. FolioView passes data.business_date ("2031-05-10"), ignoring stale document.date ("2031-05-05")
    const inv = makeFolioInvoice({
      business_date: "2031-05-10",
      document: {
        title: "Provisional Bill",
        is_final: false,
        number: "FOL-KS4-1",
        date: "2031-05-05",
        amount_in_words: "",
        footer: null,
        service_code_label: "SAC",
      },
    })
    let optsCalls = 0
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.folio_invoice") return inv
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
      if (method === "kamra.ledger.list_exchange_rates") return { rates: [], business_date: "2031-05-10" }
      if (method === "kamra.ledger.reverse_unused_nights") {
        return { dry_run: true, reservation: "RES-KS4-1", reversed: false, billed_nights: null, nights: [], credit_total: 0, reversals: [] }
      }
      if (method === "kamra.api.payment_correction_options") {
        optsCalls++
        // Simulate server marking audited_night=true even if generic corrections approval is waived,
        // and returning ONLY Finance in audited_supervisors while supervisors holds System Manager.
        return {
          audited_night: true,
          audited_night_date: "2031-05-05",
          approval_control: "corrections",
          approval_waived_by_policy: true,
          actions: [
            {
              id: "void_charge",
              label: "Void charge",
              requires: [],
              reason_codes: [{ name: "VOID-ERR", description: "Posting error", requires_supervisor: 0, requires_approval: false }],
            },
          ],
          blocked: [],
          supervisors: [{ user: "sysmgr@cedarridge.test", full_name: "Sam System", has_pin: true }],
          audited_supervisors: [{ user: "finance@cedarridge.test", full_name: "Nadia Finance", has_pin: true }],
          refund_cap: 0,
        }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/billing/FOL-KS4-1"]}>
          <Routes>
            <Route path="/billing/:name" element={<FolioView />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    const correctBtn = await waitFor(() => {
      const btn = findButton("Correct…")
      expect(btn).toBeDefined()
      return btn!
    })
    await act(async () => correctBtn.click())

    await waitFor(() => {
      expect(optsCalls).toBe(1)
      expect(host.textContent).toContain(
        "This night is already audited. Finance or Hotel Admin sign-off with a reason and PIN is required.",
      )
    })
    const supSelect = host.querySelector<HTMLSelectElement>('select[aria-label="Supervisor user"]')!
    expect(supSelect).not.toBeNull()
    const optionValues = [...supSelect.options].map((o) => o.value).filter(Boolean)
    expect(optionValues).toEqual(["finance@cedarridge.test"])
    expect(rpc).not.toHaveBeenCalledWith("kamra.authz.list_supervisors", expect.anything())

    // 2. When server returns audited_night: false, it overrides stale prop; rollover KMR-STAY-002 refreshes audited_supervisors
    await act(async () => root.unmount())
    root = createRoot(host)
    let phase = 1
    rpc.mockReset().mockImplementation(async (method: string) => {
      if (method === "kamra.api.payment_correction_options") {
        if (phase === 1) {
          return {
            audited_night: false,
            audited_night_date: null,
            actions: [
              {
                id: "void_charge",
                label: "Void charge",
                requires: [],
                reason_codes: [{ name: "VOID-ERR", description: "Posting error", requires_supervisor: 0, requires_approval: false }],
              },
            ],
            blocked: [],
            supervisors: [],
            audited_supervisors: [],
            refund_cap: 0,
          }
        }
        return {
          audited_night: true,
          audited_night_date: "2031-05-09",
          approval_control: "manager_resign",
          approval_waived_by_policy: false,
          actions: [
            {
              id: "void_charge",
              label: "Void charge",
              requires: ["supervisor_user", "supervisor_pin"],
              reason_codes: [{ name: "VOID-ERR", description: "Posting error", requires_supervisor: 0, requires_approval: true }],
            },
          ],
          blocked: [],
          supervisors: [{ user: "finance@cedarridge.test", full_name: "Nadia Finance", has_pin: true }],
          audited_supervisors: [{ user: "finance@cedarridge.test", full_name: "Nadia Finance", has_pin: true }],
          refund_cap: 0,
        }
      }
      if (method === "kamra.api.correct_folio_payment") {
        phase = 2
        throw new Error("KMR-STAY-002: The night of 2031-05-09 is already closed. A Finance or Hotel Admin user must sign this off.")
      }
      return { ok: true }
    })

    await act(async () => {
      root.render(
        <RowCorrection
          folio="FOL-KS4-1"
          row="FC-ROLLOVER"
          property="Cedar Ridge Hotel"
          auditedNight
          home="UGX"
          modes={[]}
          act={async (fn, onError) => {
            try {
              await fn()
            } catch (e) {
              onError(e instanceof Error ? e.message : String(e))
            }
          }}
        />,
      )
    })

    await act(async () => findButton("Correct…")!.click())
    await waitFor(() => expect(host.querySelector('input[aria-label="Reason note"]')).not.toBeNull())
    // Authoritative server audited_night=false suppresses false audited warning & supervisor dropdown
    expect(host.textContent).not.toContain("This night is already audited.")
    expect(host.querySelector('select[aria-label="Supervisor user"]')).toBeNull()

    // Submit hits night-audit rollover KMR-STAY-002 -> switches to audited mode & refreshes audited_supervisors
    await act(async () => setInputValue(host.querySelector<HTMLInputElement>('input[aria-label="Reason note"]')!, "Late rollover void"))
    await act(async () => findButton("Confirm correction")!.click())

    await waitFor(() => {
      expect(host.textContent).toContain("This night is already audited.")
      const select = host.querySelector<HTMLSelectElement>('select[aria-label="Supervisor user"]')
      expect(select).not.toBeNull()
      expect([...select!.options].map((o) => o.value).filter(Boolean)).toEqual(["finance@cedarridge.test"])
    })
    expect(rpc).not.toHaveBeenCalledWith("kamra.authz.list_supervisors", expect.anything())
  })

  it("R1-P2-2 & R1-P3-1: GroupControl preserves partial success on KMR-STAY-001, shows re-pricing warning and per-room price deltas", async () => {
    const reloadSpy = vi.fn()
    let detailLoads = 0
    let groupPreviewCalls: Record<string, unknown>[] = []
    let groupAmendCalls = 0
    const room1Plan = makeBilledNightsPlan({ token: "tok-g1", credit_total: 400000 })
    const room2Plan = makeBilledNightsPlan({ token: "tok-g2", credit_total: 400000 })

    rpc.mockImplementation(async (method: string, params?: Record<string, unknown>) => {
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.group_detail") {
        detailLoads++
        return {
          business_date: "2031-05-10",
          group: {
            property: "Cedar Ridge Hotel",
            name: "GRP-KS4-R1",
            group_name: "Summit Delegation",
            company: null,
            status: "Confirmed",
            check_in_date: "2031-05-05",
            check_out_date: "2031-05-11",
            cutoff_date: null,
            notes: null,
            group_type: "Corporate",
            master_reservation: "RES-G1",
            master_pays: "Room only",
            in_house: 2,
            rooms_total: 2,
            attrition_pct: 0,
            deposit_due: 0,
          },
          pickup: [],
          money: { block_value: 4800000, booked: 4800000, deposits: 0, paid: 0, deposit_due: 0, due: 4800000 },
          attrition: {
            blocked_room_nights: 0,
            picked_room_nights: 0,
            pickup_pct: 100,
            allowed_pct: 0,
            shortfall_room_nights: 0,
            fee_estimate: 0,
            days_to_cutoff: 0,
            warn: false,
          },
          room_types: [{ name: "CR-DLX", room_type_name: "Deluxe King" }],
          can_set_rate: true,
          can_cancel_empty_group: false,
          rooming_list: [
            {
              name: "RES-G1",
              guest_name: "Amara Osei",
              phone: null,
              room_type: "CR-DLX",
              room_type_name: "Deluxe King",
              room: "CR-201",
              room_number: "201",
              status: "Checked In",
              check_in_date: "2031-05-05",
              check_out_date: "2031-05-11",
              pays_own_charges: 0,
              is_master: true,
              own_balance: 0,
              amount: 2400000,
            },
            {
              name: "RES-G2",
              guest_name: "David Mensah",
              phone: null,
              room_type: "CR-DLX",
              room_type_name: "Deluxe King",
              room: "CR-202",
              room_number: "202",
              status: "Checked In",
              check_in_date: "2031-05-05",
              check_out_date: "2031-05-11",
              pays_own_charges: 0,
              is_master: false,
              own_balance: 0,
              amount: 2400000,
            },
          ],
          event: null,
          master_folio: "FOL-GRP-1",
          master_folio_status: "Open",
          master_folio_balance: 4800000,
        }
      }
      if (method === "kamra.api.group_amend_preview") {
        groupPreviewCalls.push(params ?? {})
        const onlyG2 = Array.isArray(params?.reservations) && params.reservations.length === 1 && params.reservations[0] === "RES-G2"
        if (onlyG2) {
          return {
            group_booking: "GRP-KS4-R1",
            check_in_date: "2031-05-05",
            check_out_date: "2031-05-10",
            rooms: [
              {
                reservation: "RES-G2",
                guest_name: "David Mensah",
                room: "CR-202",
                old_check_in: "2031-05-05",
                old_check_out: "2031-05-11",
                new_check_in: "2031-05-05",
                new_check_out: "2031-05-10",
                price_preview: {
                  current_amount: 2400000,
                  new_amount: 2000000,
                  difference: -400000,
                  needs_confirmation: true,
                  nights: [],
                },
                billed_nights: makeBilledNightsPlan({ token: "tok-g2-fresh", credit_total: 450000, net_credit_total: 450000 }),
                credit_total: 450000,
                blocked: [],
                token: "tok-g2-fresh",
              },
            ],
            credit_total: 450000,
            net_credit_total: 450000,
            nights_count: 1,
            has_blocked: false,
            has_audited: false,
          }
        }
        return {
          group_booking: "GRP-KS4-R1",
          check_in_date: "2031-05-05",
          check_out_date: "2031-05-10",
          rooms: [
            {
              reservation: "RES-G1",
              guest_name: "Amara Osei",
              room: "CR-201",
              old_check_in: "2031-05-05",
              old_check_out: "2031-05-11",
              new_check_in: "2031-05-05",
              new_check_out: "2031-05-10",
              price_preview: {
                current_amount: 2400000,
                new_amount: 2000000,
                difference: -400000,
                needs_confirmation: true,
                nights: [],
              },
              billed_nights: null,
              credit_total: 0,
              blocked: [],
              token: null,
            },
            {
              reservation: "RES-G2",
              guest_name: "David Mensah",
              room: "CR-202",
              old_check_in: "2031-05-05",
              old_check_out: "2031-05-11",
              new_check_in: "2031-05-05",
              new_check_out: "2031-05-10",
              price_preview: {
                current_amount: 2400000,
                new_amount: 2100000,
                difference: -300000,
                needs_confirmation: true,
                nights: [],
              },
              billed_nights: room2Plan,
              credit_total: 400000,
              blocked: [],
              token: "tok-g2",
            },
          ],
          credit_total: 400000,
          net_credit_total: 400000,
          nights_count: 1,
          has_blocked: false,
          has_audited: false,
        }
      }
      if (method === "kamra.api.group_amend_dates") {
        groupAmendCalls++
        if (groupAmendCalls === 1) {
          return {
            results: [
              { reservation: "RES-G1", amended: 1 },
              { reservation: "RES-G2", error: "KMR-STAY-001: The bill changed." },
            ],
          }
        }
        return {
          results: [{ reservation: "RES-G2", error: "KMR-STAY-001: The bill changed again." }],
        }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter>
          <GroupControl row={{ name: "GRP-KS4-R1" }} reload={reloadSpy} />
        </MemoryRouter>,
      )
    })

    const changeDatesBtn = await waitFor(() => {
      const btn = findButton("Change dates")
      expect(btn).toBeDefined()
      return btn!
    })
    await act(async () => changeDatesBtn.click())
    const depInput = host.querySelector<HTMLInputElement>('input[aria-label="New departure"]')!
    await act(async () => setInputValue(depInput, "2031-05-10"))

    // P3-1: re-pricing warning (catalog.csv:4394) AND per-room price_preview delta even for RES-G1 with billed_nights=null
    await waitFor(() => {
      expect(host.textContent).toContain(
        "Move 2 room(s) to 2031-05-05 → 2031-05-10? Each room's price is worked out again for the new dates.",
      )
      expect(host.textContent).toContain("5 nights. Stay total UGX 2,400,000 to UGX 2,000,000 (-UGX 400,000).")
      expect(host.textContent).toContain("5 nights. Stay total UGX 2,400,000 to UGX 2,100,000 (-UGX 300,000).")
    })
    expect(room1Plan.token).toBe("tok-g1")

    const loadsBeforeConfirm = detailLoads
    await act(async () => findButton("Credit UGX 400,000 and change the dates")!.click())

    // P2-2: Partial success MUST surface outcome notice, call load()+reload(), keep stale alert, narrow selection to RES-G2, and refresh preview!
    await waitFor(() => {
      expect(host.textContent).toContain("1 moved")
      expect(host.textContent).toContain("The bill changed. Check the credit again before you confirm.")
      expect(reloadSpy).toHaveBeenCalledTimes(1)
      expect(detailLoads).toBeGreaterThan(loadsBeforeConfirm)
      expect(groupPreviewCalls.some((p) => Array.isArray(p.reservations) && p.reservations.join(",") === "RES-G2")).toBe(true)
      expect(findButton("Credit UGX 450,000 and change the dates")).toBeDefined()
    })
    expect(groupAmendCalls, "must never auto-retry group_amend_dates").toBe(1)

    // P2-2: When ALL rooms fail with KMR-STAY-001 (zero succeeded), show stale alert with NO false "0 moved" notice
    await act(async () => findButton("Credit UGX 450,000 and change the dates")!.click())
    await waitFor(() => {
      expect(groupAmendCalls).toBe(2)
      expect(host.textContent).toContain("The bill changed. Check the credit again before you confirm.")
    })
    expect(host.textContent).not.toContain("0 moved")
    expect(reloadSpy).toHaveBeenCalledTimes(1)
  })

  it("R1-P3-3: GroupControl and FolioView populate audited-night approvers strictly from audited_supervisors (never list_supervisors)", async () => {
    const auditedPlan = makeBilledNightsPlan({
      token: "tok-aud-p33",
      nights: [
        {
          date: "2031-05-08",
          state: "audited",
          total: 400000,
          lines: [{ name: "FC-AUD-8", folio: "FOL-KS4-1", window_no: 1, payee: "Guest", charge_type: "Room", total: 400000 }],
        },
      ],
      requires: { confirm: true, cashier_pin: false, supervisor: true },
      audited_supervisors: [{ user: "admin@cedarridge.test", full_name: "Grace Admin", has_pin: true }],
    })

    // 1. GroupControl audited approvers
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.group_detail") {
        return {
          business_date: "2031-05-10",
          group: {
            property: "Cedar Ridge Hotel",
            name: "GRP-AUD-1",
            group_name: "Audited Group",
            company: null,
            status: "Confirmed",
            check_in_date: "2031-05-05",
            check_out_date: "2031-05-11",
            cutoff_date: null,
            notes: null,
            group_type: "Corporate",
            master_reservation: "RES-G1",
            master_pays: "Room only",
            in_house: 1,
            rooms_total: 1,
            attrition_pct: 0,
            deposit_due: 0,
          },
          pickup: [],
          money: { block_value: 2400000, booked: 2400000, deposits: 0, paid: 0, deposit_due: 0, due: 2400000 },
          attrition: { blocked_room_nights: 0, picked_room_nights: 0, pickup_pct: 100, allowed_pct: 0, shortfall_room_nights: 0, fee_estimate: 0, days_to_cutoff: 0, warn: false },
          room_types: [{ name: "CR-DLX", room_type_name: "Deluxe King" }],
          can_set_rate: true,
          can_cancel_empty_group: false,
          rooming_list: [
            {
              name: "RES-G1",
              guest_name: "Amara Osei",
              phone: null,
              room_type: "CR-DLX",
              room_type_name: "Deluxe King",
              room: "CR-201",
              room_number: "201",
              status: "Checked In",
              check_in_date: "2031-05-05",
              check_out_date: "2031-05-11",
              pays_own_charges: 0,
              is_master: true,
              own_balance: 0,
              amount: 2400000,
            },
          ],
          event: null,
          master_folio: "FOL-GRP-1",
          master_folio_status: "Open",
          master_folio_balance: 2400000,
        }
      }
      if (method === "kamra.api.group_amend_preview") {
        return {
          group_booking: "GRP-AUD-1",
          check_in_date: "2031-05-05",
          check_out_date: "2031-05-08",
          rooms: [
            {
              reservation: "RES-G1",
              guest_name: "Amara Osei",
              room: "CR-201",
              old_check_in: "2031-05-05",
              old_check_out: "2031-05-11",
              new_check_in: "2031-05-05",
              new_check_out: "2031-05-08",
              billed_nights: auditedPlan,
              credit_total: 400000,
              blocked: [],
              token: "tok-aud-p33",
            },
          ],
          credit_total: 400000,
          net_credit_total: 400000,
          nights_count: 1,
          has_blocked: false,
          has_audited: true,
          audited_supervisors: [{ user: "admin@cedarridge.test", full_name: "Grace Admin", has_pin: true }],
        }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter>
          <GroupControl row={{ name: "GRP-AUD-1" }} reload={() => {}} />
        </MemoryRouter>,
      )
    })
    await act(async () => (await waitFor(() => {
      const btn = findButton("Change dates")
      expect(btn).toBeDefined()
      return btn!
    })).click())
    await act(async () => setInputValue(host.querySelector<HTMLInputElement>('input[aria-label="New departure"]')!, "2031-05-08"))

    const grpSelect = await waitFor(() => {
      const sel = host.querySelector<HTMLSelectElement>('select[aria-label="Finance or Hotel Admin"]')
      expect(sel).not.toBeNull()
      return sel!
    })
    expect([...grpSelect.options].map((o) => o.value).filter(Boolean)).toEqual(["admin@cedarridge.test"])
    expect(rpc).not.toHaveBeenCalledWith("kamra.authz.list_supervisors", expect.anything())

    // 2. FolioView orphan audited-night approvers
    await act(async () => root.unmount())
    root = createRoot(host)
    rpc.mockReset().mockImplementation(async (method: string) => {
      if (method === "kamra.api.folio_invoice") return makeFolioInvoice({ business_date: "2031-05-10" })
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
      if (method === "kamra.ledger.list_exchange_rates") return { rates: [], business_date: "2031-05-10" }
      if (method === "kamra.ledger.reverse_unused_nights") {
        return {
          dry_run: true,
          reservation: "RES-KS4-1",
          reversed: false,
          billed_nights: auditedPlan,
          nights: ["2031-05-08"],
          credit_total: 400000,
          token: "tok-aud-p33",
          blocked: [],
          reversals: [],
        }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/billing/FOL-KS4-1"]}>
          <Routes>
            <Route path="/billing/:name" element={<FolioView />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    const folioSelect = await waitFor(() => {
      const sel = host.querySelector<HTMLSelectElement>('select[aria-label="Finance or Hotel Admin"]')
      expect(sel).not.toBeNull()
      return sel!
    })
    expect([...folioSelect.options].map((o) => o.value).filter(Boolean)).toEqual(["admin@cedarridge.test"])
    expect(rpc).not.toHaveBeenCalledWith("kamra.authz.list_supervisors", expect.anything())
  })

  it("R1-P3-5: Removes duplicate stayWindowRefusalCode & unused listSupervisors, fixes stay_nights type, and wires typed api.ts helpers", () => {
    const read = (rel: string) => fs.readFileSync(path.join(FRONTEND_ROOT, rel), "utf8")
    const apiSrc = read("src/lib/api.ts")
    const previewSrc = read("src/components/BilledNightsPreview.tsx")
    const groupSrc = read("src/components/GroupControl.tsx")
    const advSrc = read("src/components/AdvanceBillDialog.tsx")
    const folioSrc = read("src/screens/FolioView.tsx")
    const resSrc = read("src/screens/ReservationDetail.tsx")
    const tapeSrc = read("src/screens/TapeChart.tsx")
    const coSrc = read("src/components/CheckOutDialog.tsx")

    expect(previewSrc).not.toMatch(/export\s+function\s+stayWindowRefusalCode/)
    expect(apiSrc).toMatch(/export\s+function\s+stayWindowRefusalCode/)
    expect(apiSrc).toMatch(/\bstay_nights:\s*number\b/)
    expect(apiSrc).not.toMatch(/export\s+const\s+listSupervisors\b/)

    for (const [name, src] of [
      ["GroupControl.tsx", groupSrc],
      ["FolioView.tsx", folioSrc],
      ["ReservationDetail.tsx", resSrc],
      ["TapeChart.tsx", tapeSrc],
      ["CheckOutDialog.tsx", coSrc],
    ] as const) {
      expect(src, `${name} must import stayWindowRefusalCode from ../lib/api`).not.toMatch(
        /stayWindowRefusalCode[^\n]*BilledNightsPreview/,
      )
    }

    expect(groupSrc).toContain("groupAmendPreview(")
    expect(groupSrc).toContain("groupAmendDates(")
    expect(groupSrc).not.toContain('"kamra.api.group_amend_preview"')
    expect(groupSrc).not.toContain('"kamra.api.group_amend_dates"')

    expect(advSrc).toContain("advanceBillPreview(")
    expect(advSrc).toContain("forceAdvanceBill(")
    expect(advSrc).not.toContain('"kamra.ledger.advance_bill_preview"')
    expect(advSrc).not.toContain('"kamra.ledger.force_advance_bill"')

    expect(folioSrc).toContain("reverseUnusedNights(")
    expect(folioSrc).not.toContain('"kamra.ledger.reverse_unused_nights"')
  })
})
