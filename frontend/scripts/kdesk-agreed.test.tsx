// @vitest-environment jsdom
/**
 * RED->GREEN tests for Kamra PR K-DESK-AGREED frontend display + 8-language i18n:
 * - ReservationDetail displays persisted desk_agreed / agreed_override terms:
 *   e.g. "Agreed: EUR 100.00 (excl. VAT) @ 4,545.45 = UGX 454,545; published UGX 629,768",
 *   "(incl. VAT)" for gross, and home-currency terms without redundant "@ 1.00 = ...".
 * - FolioView displays persisted agreed terms on the folio view.
 * - ReservationDetail Amend Stay preview displays per-added-night basis
 *   ("Agreed rate" vs "Current rate") and KMR-RATE-004 supervisor PIN sign-off,
 *   forwarding supervisor_user & supervisor_pin to kamra.api.amend_stay.
 * - All 8 locales in catalog.csv (UTF-8 BOM, 13 columns), locales/*.json, and
 *   kamra/translations/*.csv contain complete, placeholder-matched translations.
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
    reverseUnusedNights: (reservation: string, opts: Record<string, unknown> = {}) =>
      rpc("kamra.ledger.reverse_unused_nights", { reservation, ...opts }),
    getCurrentProperty: () => "Tankhill Inn",
    frappeFetch: async (p: string) => ({ data: p.includes("?") ? [] : {} }),
    newIdempotencyKey: () => "kdesk-agreed-idem",
  }
})

vi.mock("../src/lib/auth", () => ({
  useAuth: () => ({
    status: "authed",
    user: "desk@tankhill.local",
    roles: ["Front Desk"],
    proformaDeliveryOnly: false,
  }),
}))

vi.mock("../src/lib/realtime", () => ({
  useRealtime: () => {},
}))

vi.mock("../src/AppShell", () => ({ default: () => <Outlet /> }))

import ReservationDetail from "../src/screens/ReservationDetail"
import FolioView from "../src/screens/FolioView"
import { adoptUiLocale } from "../src/lib/money"

const FRONTEND_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..")
const REPO_ROOT = path.resolve(FRONTEND_ROOT, "..")

const UGX_LOCALE = {
  currency: "UGX",
  currency_symbol: "UGX ",
  decimals: 0,
  locale: "en-US",
  tax_label: "VAT",
  tax_rates: [0, 18],
  payment_modes: ["Cash", "Card"],
  integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
}

const DESK_AGREED_EUR = {
  currency: "EUR",
  amount: 100,
  basis: "net",
  home_amount: 454545,
  published_home: 629768,
  fx_rate: 4545.45,
  fx_date: "2026-12-10",
  fx_source: "CE-EUR-2026-12-10",
  reason_code: "RATE-PROMO",
  note: "Email agreement",
  set_by: "desk@tankhill.local",
  set_at: "2026-12-10 10:00:00",
}

function makeReservationDetail(overrides: Record<string, unknown> = {}) {
  return {
    name: "RES-2026-00401",
    property: "Tankhill Inn",
    property_currency: "UGX",
    rate_currency: "UGX",
    status: "Confirmed",
    source: "Direct",
    channel: null,
    booking_type: "Individual",
    check_in_date: "2026-12-11",
    check_out_date: "2026-12-13",
    nights: 2,
    adults: 2,
    children: 0,
    room: "Tankhill Inn-301",
    room_number: "301",
    room_type: "Tankhill Inn-STD",
    room_type_name: "Standard Room",
    meal_plan: null,
    rate_plan: "BAR-UGX",
    rate_plan_name: "BAR UGX",
    rate_plans: [],
    special_requests: null,
    eta: null,
    night_rates: [
      {
        date: "2026-12-11",
        rate: 454545,
        base_rate: 629768,
        entry_base_rate: 629768,
        entry_rate: 454545,
        discount_amount: 175223,
        discount_type: "Amount",
        discount_value: 175223,
        discount_reason: "RATE-PROMO",
        demand_premium_pct: 0,
      },
      {
        date: "2026-12-12",
        rate: 454545,
        base_rate: 629768,
        entry_base_rate: 629768,
        entry_rate: 454545,
        discount_amount: 175223,
        discount_type: "Amount",
        discount_value: 175223,
        discount_reason: "RATE-PROMO",
        demand_premium_pct: 0,
      },
    ],
    discount: {
      discount_type: null,
      discount_value: 0,
      discount_reason: "RATE-PROMO",
      fixed_rate: 0,
      rate_currency: "UGX",
      property_currency: "UGX",
    },
    desk_agreed: DESK_AGREED_EUR,
    agreed_currency: "EUR",
    agreed_amount: 100,
    agreed_basis: "net",
    agreed_fx_rate: 4545.45,
    agreed_fx_date: "2026-12-10",
    agreed_rate: 629768,
    precheckin_status: "Not Started",
    precheckin_token: null,
    amount_after_tax: 909090,
    advance_paid: 0,
    company: null,
    travel_agent: null,
    folio_name: "FOL-2026-00401",
    money: { total: 909090, paid: 0, due: 909090, has_folio: false, source: "booking" },
    deposit: { can_take: false, paid: 0, expected: 0, due: 0, policy: null },
    security_deposit: null,
    guest: {
      name: "GUEST-401",
      full_name: "Amina Okello",
      phone: "+256700000401",
      email: "amina@example.com",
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
    group: null,
    actions: {
      can_check_in: true,
      can_check_out: false,
      can_cancel: true,
      can_quote: true,
      can_amend: true,
      can_set_rate: false,
      can_reinstate: false,
    },
    warnings: { id_document_missing: false, id_unverified: false },
    checkin_backfill: [],
    business_date: "2026-12-10",
    alerts: { blocking_count: 0, warning_count: 0, info_count: 0, items: [] },
    ...overrides,
  }
}

function makeFolioInvoice(stayOverrides: Record<string, unknown> = {}) {
  return {
    folio: {
      name: "FOL-2026-00401",
      property: "Tankhill Inn",
      status: "Open",
      folio_type: "Guest",
      invoice_number: null,
      guest_name: "Amina Okello",
      charges: [],
      payments: [],
      charges_total: 909090,
      tax_total: 0,
      grand_total: 909090,
      payments_total: 0,
      balance: 909090,
    },
    property: {
      currency: "UGX",
      currency_symbol: "UGX ",
      decimals: 0,
      locale: "en-US",
      name: "Tankhill Inn",
      legal_name: null,
      logo_url: null,
      address: "Kampala",
      state: null,
      gstin: null,
      phone: null,
      email: null,
      sac: null,
      place_of_supply: null,
      tax_label: "VAT",
    },
    guest: { name: "Amina Okello", phone: null, email: null, nationality: null, address: "", id_type: null },
    stay: {
      reservation: "RES-2026-00401",
      status: "Checked In",
      check_in: "2026-12-11",
      check_out: "2026-12-13",
      arrival: null,
      departure: null,
      nights: 2,
      adults: 2,
      children: 0,
      pax: 2,
      meal_plan: null,
      room_type: "Tankhill Inn-STD",
      room_type_name: "Standard Room",
      room: "Tankhill Inn-301",
      room_number: "301",
      company: null,
      group_booking: null,
      booked_by_name: null,
      booked_by_phone: null,
      contact_preference: null,
      agreed_rate: 629768,
      desk_agreed: DESK_AGREED_EUR,
      agreed_currency: "EUR",
      agreed_amount: 100,
      agreed_basis: "net",
      agreed_fx_rate: 4545.45,
      agreed_fx_date: "2026-12-10",
      reference_currency: null,
      ...stayOverrides,
    },
    document: {
      title: "Provisional Folio",
      is_final: false,
      number: "FOL-2026-00401",
      date: "2026-12-11",
      amount_in_words: "",
      footer: null,
      service_code_label: "Code",
    },
    can_generate_proforma: false,
    can_deliver_proforma: false,
    lines: [],
    summary_by_head: [],
    tax_summary: [],
    gst_summary: [],
    bill_to: null,
  }
}

const KDESK_I18N_KEYS = [
  "Agreed: {amount} ({basis}) @ {rate} = {home}; published {published}",
  "Agreed: {amount} ({basis}) @ {rate} = {home}",
  "Agreed: {amount} @ {rate} = {home}; published {published}",
  "Agreed: {amount} @ {rate} = {home}",
  "Agreed: {amount} ({basis}); published {published}",
  "Agreed: {amount} ({basis})",
  "Agreed: {amount}; published {published}",
  "Agreed: {amount}",
  "excl. {tax}",
  "incl. {tax}",
  "Added nights",
  "Agreed rate",
  "Current rate",
  "published {published}, discount {discount}",
  "Carry agreed price",
  "When a desk-agreed stay is extended",
] as const

const ALL_FRONTEND_LOCALES = ["ar", "de", "es", "fil", "fr", "id", "pt", "zh-CN"] as const
const ALL_BACKEND_LOCALES = ["ar", "de", "es", "fil", "fr", "id", "pt", "zh"] as const

describe("K-DESK-AGREED UI & i18n", () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(() => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    vi.stubGlobal("localStorage", jsdom.window.localStorage)
    adoptUiLocale(UGX_LOCALE)
    host = document.createElement("div")
    document.body.append(host)
    root = createRoot(host)
    rpc.mockReset()
  })

  afterEach(async () => {
    await act(async () => root.unmount())
    host.remove()
    localStorage.clear()
    vi.unstubAllGlobals()
  })

  async function renderReservationDetail(detailOverrides: Record<string, unknown> = {}, previewResp?: unknown) {
    const detail = makeReservationDetail(detailOverrides)
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.reservation_detail") return detail
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.api.amend_stay_preview") return previewResp ?? null
      if (method === "kamra.api.amend_stay") return { ok: true, nights: 3, amount_after_tax: 1363635 }
      if (method === "kamra.api.reservation_changes") return { entries: [] }
      if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
      if (method === "kamra.packages.package_allowance_summary") return null
      if (method === "kamra.fixed_charges.list_fixed_charges") return { rows: [] }
      if (method === "kamra.traces.list_alerts") return []
      if (method === "kamra.ledger.list_reason_codes") return []
      return {}
    })
    await act(async () => {
      root.render(
        <MemoryRouter>
          <ReservationDetail
            name="RES-2026-00401"
            row={{ name: "RES-2026-00401", guest_name: "Amina Okello", status: "Confirmed" }}
            onClose={() => {}}
            reload={() => {}}
          />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(
      async () => {
        await act(() => new Promise((r) => setTimeout(r, 10)))
        expect(host.textContent).toContain("Amina Okello")
      },
      { interval: 10, timeout: 5000 },
    )
  }

  it("renders foreign desk-agreed terms (excl. VAT) on ReservationDetail", async () => {
    await renderReservationDetail()
    const banner = host.querySelector("[data-agreed-terms]")
    expect(banner, "ReservationDetail must display persisted agreed terms").not.toBeNull()
    expect(banner!.textContent).toContain(
      "Agreed: EUR 100.00 (excl. VAT) @ 4,545.45 = UGX 454,545; published UGX 629,768",
    )
  })

  it("renders manager gross terms and home-currency agreed terms without redundant @ 1.00 = ...", async () => {
    await renderReservationDetail({
      desk_agreed: null,
      agreed_override: {
        currency: "USD",
        amount: 130,
        basis: "gross",
        fx_rate: 4198.45,
        fx_date: "2026-12-10",
        home_amount: 545799,
      },
      agreed_currency: "USD",
      agreed_amount: 130,
      agreed_basis: "gross",
      agreed_fx_rate: 4198.45,
    })
    const mgrBanner = host.querySelector("[data-agreed-terms]")
    expect(mgrBanner).not.toBeNull()
    expect(mgrBanner!.textContent).toContain("Agreed: USD 130.00 (incl. VAT) @ 4,198.45 = UGX 545,799")

    await act(async () => root.unmount())
    root = createRoot(host)

    await renderReservationDetail({
      desk_agreed: {
        currency: "UGX",
        amount: 500000,
        basis: "gross",
        home_amount: 500000,
        published_home: 629768,
        fx_rate: 1,
        fx_date: "2026-12-10",
        reason_code: "RATE-PROMO",
      },
      agreed_override: null,
      agreed_currency: "UGX",
      agreed_amount: 500000,
      agreed_basis: "gross",
      agreed_fx_rate: 1,
    })
    const homeBanner = host.querySelector("[data-agreed-terms]")
    expect(homeBanner).not.toBeNull()
    expect(homeBanner!.textContent).toContain("Agreed: UGX 500,000 (incl. VAT); published UGX 629,768")
    expect(homeBanner!.textContent).not.toContain("@ 1")
    expect(homeBanner!.textContent).not.toContain("= UGX")
  })

  it("renders persisted desk-agreed terms on FolioView", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.folio_invoice") return makeFolioInvoice()
      if (method === "kamra.api.property_locale") return UGX_LOCALE
      if (method === "kamra.ledger.list_exchange_rates") {
        return { settlement_rates: [], rates: [], business_date: "2026-12-10" }
      }
      if (method === "kamra.cashier.my_till") return { open: true, property: "Tankhill Inn", terminal_links: [] }
      if (method === "kamra.api.linked_records") return { folios: [], reservations: [] }
      if (method === "kamra.api.correct_charged_nights") return { nights: [] }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/billing/FOL-2026-00401"]}>
          <Routes>
            <Route path="/billing/:name" element={<FolioView />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    await vi.waitFor(
      async () => {
        await act(() => new Promise((r) => setTimeout(r, 10)))
        expect(host.textContent).toContain("Amina Okello")
      },
      { interval: 10, timeout: 5000 },
    )

    const banner = host.querySelector("[data-agreed-terms]")
    expect(banner, "FolioView must display persisted agreed terms").not.toBeNull()
    expect(banner!.textContent).toContain(
      "Agreed: EUR 100.00 (excl. VAT) @ 4,545.45 = UGX 454,545; published UGX 629,768",
    )
  })

  it("renders added-night rate basis (Agreed rate vs Current rate) and KMR-RATE-004 supervisor PIN sign-off in Amend Stay preview", async () => {
    const kmrMessage =
      "KMR-RATE-004: Night 2026-12-13's published price rose; keeping the agreed EUR 100.00 is a 43.18% cut, over the desk's 30%. A manager signs it off with their PIN, or price the added night at the current rate. Nothing was changed."
    const previewResp = {
      current_amount: 909090,
      new_amount: 1763635,
      difference: 854545,
      needs_confirmation: true,
      extension_rate_policy: "Carry agreed price",
      desk_agreed: DESK_AGREED_EUR,
      nights: [
        { date: "2026-12-11", rate: 454545, demand_premium_pct: 0 },
        { date: "2026-12-12", rate: 454545, demand_premium_pct: 0 },
        { date: "2026-12-13", rate: 454545, demand_premium_pct: 0 },
        { date: "2026-12-14", rate: 400000, demand_premium_pct: 0 },
      ],
      added_nights: [
        {
          date: "2026-12-13",
          basis: "agreed",
          published_rate: 800000,
          applied_rate: 454545,
          discount: 345455,
          currency: "UGX",
        },
        {
          date: "2026-12-14",
          basis: "current",
          published_rate: 400000,
          applied_rate: 400000,
          discount: 0,
          currency: "UGX",
        },
      ],
      needs_supervisor: true,
      supervisors: [{ user: "gm@tankhill.local", full_name: "Grace Manager" }],
      discount_governance: {
        base_total: 1200000,
        discount_total: 345455,
        net_total: 854545,
        effective_pct: 28.79,
        max_pct: 43.18,
        limit_pct: 30,
        can_set_rate: false,
        agent: false,
        eligible: true,
        fixed_rate: 0,
        comp: false,
        floor_breach: [],
        reason_requires_supervisor: false,
        reason_ok: true,
        needs_supervisor: true,
        supervisors: [{ user: "gm@tankhill.local", full_name: "Grace Manager" }],
        refusal_code: "KMR-RATE-004",
        refusal_message: kmrMessage,
      },
      comp_governance: null,
      billed_nights: null,
    }

    await renderReservationDetail({}, previewResp)

    // Change check-out date from 2026-12-13 to 2026-12-15
    const dateInputs = [...host.querySelectorAll<HTMLInputElement>('input[type="date"]')]
    expect(dateInputs.length).toBeGreaterThanOrEqual(2)
    const coInput = dateInputs[1]
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!
    await act(async () => {
      setter.call(coInput, "2026-12-15")
      coInput.dispatchEvent(new Event("input", { bubbles: true }))
      coInput.dispatchEvent(new Event("change", { bubbles: true }))
    })

    await vi.waitFor(
      async () => {
        await act(() => new Promise((r) => setTimeout(r, 15)))
        expect(host.textContent).toContain("Stay total")
      },
      { interval: 10, timeout: 3000 },
    )

    const addedBox = host.querySelector("[data-added-nights-preview]")
    expect(addedBox, "Amend Stay preview must itemize added nights with rate basis").not.toBeNull()
    expect(addedBox!.textContent).toContain("2026-12-13")
    expect(addedBox!.textContent).toContain("Agreed rate")
    expect(addedBox!.textContent).toContain("2026-12-14")
    expect(addedBox!.textContent).toContain("Current rate")

    // KMR-RATE-004 explanation shown in SupervisorSignOff
    expect(host.textContent).toContain("KMR-RATE-004")

    // Confirm button disabled until PIN entered
    const confirmBtn = [...host.querySelectorAll<HTMLButtonElement>("button")].find((b) =>
      b.textContent?.includes("Confirm new dates and price"),
    )!
    expect(confirmBtn).toBeDefined()
    expect(confirmBtn.disabled).toBe(true)

    // Enter manager PIN (single supervisor auto-selected)
    const pinInput = host.querySelector<HTMLInputElement>('input[aria-label="Manager PIN"]')!
    expect(pinInput).not.toBeNull()
    await act(async () => {
      setter.call(pinInput, "4321")
      pinInput.dispatchEvent(new Event("input", { bubbles: true }))
      pinInput.dispatchEvent(new Event("change", { bubbles: true }))
    })

    expect(confirmBtn.disabled).toBe(false)
    await act(async () => {
      confirmBtn.click()
    })

    const amendCall = rpc.mock.calls.find(([method]) => method === "kamra.api.amend_stay")
    expect(amendCall).toBeDefined()
    expect(amendCall![1]).toMatchObject({
      reservation: "RES-2026-00401",
      check_in_date: "2026-12-11",
      check_out_date: "2026-12-15",
      confirm_price: 1,
      supervisor_user: "gm@tankhill.local",
      supervisor_pin: "4321",
    })
  })

  it("includes complete 8-language translations in locales/*.json, catalog.csv (UTF-8 BOM), and kamra/translations/*.csv", () => {
    const placeholders = (text: string) => [...new Set([...text.matchAll(/\{(\w+)\}/g)].map((m) => m[1]))].sort()

    for (const lang of ALL_FRONTEND_LOCALES) {
      const dict = JSON.parse(
        fs.readFileSync(path.join(FRONTEND_ROOT, "src/i18n/locales", `${lang}.json`), "utf8"),
      ) as Record<string, string>
      for (const key of KDESK_I18N_KEYS) {
        expect(dict[key], `${lang}.json missing key: ${key}`).toBeTruthy()
        expect(placeholders(dict[key])).toEqual(placeholders(key))
      }
    }

    const catalogBytes = fs.readFileSync(path.join(FRONTEND_ROOT, "src/i18n/catalog.csv"))
    expect(catalogBytes[0]).toBe(0xef)
    expect(catalogBytes[1]).toBe(0xbb)
    expect(catalogBytes[2]).toBe(0xbf)
    const catalogText = catalogBytes.toString("utf8")
    for (const key of KDESK_I18N_KEYS) {
      expect(catalogText, `catalog.csv missing key: ${key}`).toContain(key)
    }

    for (const lang of ALL_BACKEND_LOCALES) {
      const csvText = fs.readFileSync(path.join(REPO_ROOT, "kamra/translations", `${lang}.csv`), "utf8")
      expect(csvText, `kamra/translations/${lang}.csv missing KMR-RATE-004`).toContain("KMR-RATE-004:")
    }
  })
})
