// @vitest-environment jsdom
/** P53 AllowanceApprovals screen contract:
 * - Lightweight read/audit view with prominent "Open in Approvals Inbox" button
 *   where an approval workflow is active, and no link to an empty inbox where it is not.
 * - A second manager approves or rejects in place; a PIN is asked only when the
 *   server requires one, and never on first render. The maker cannot self-approve.
 * - Dynamic 0/2/3dp currency precision via fmtMoney (UGX 0dp, USD 2dp, KWD 3dp).
 * - 100% Maximus white-label (zero SAP/ERPNext/Frappe/Kamra/URY strings, zero /app hrefs).
 * - Dark mode parity and RTL logical CSS classes.
 * - Complete fr & ar localization coverage for all screen strings.
 */
import fs from "node:fs"
import path from "node:path"
import { fileURLToPath } from "node:url"
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import AllowanceApprovals from "../src/screens/AllowanceApprovals"
import { adoptUiLocale } from "../src/lib/money"
import { setLang } from "../src/lib/dir"
import { ensureDictionary } from "../src/lib/locales"

const { rpc } = vi.hoisted(() => ({ rpc: vi.fn() }))

vi.mock("../src/lib/api", () => ({
  call: (method: string, params: unknown) => rpc(method, params),
  getCurrentProperty: () => "Grand Kampala",
  serverError: (error: Error) => error.message,
}))

const FRONTEND_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..")
const SCREEN_PATH = path.join(FRONTEND_ROOT, "src/screens/AllowanceApprovals.tsx")

const SAMPLE_ROWS = {
  Pending: [
    {
      name: "ALW-00010",
      serial: null,
      folio: "FOL-2026-00010",
      amount: 150000,
      reason: "Late check-in compensation",
      status: "Pending",
      requested_by: "desk@alpha.ug",
      requested_on: "2026-11-25 09:30:00",
      channel: "Desk",
      decided_by: null,
      decided_on: null,
      decision_note: null,
      guest_name: "Amina Okello",
      room: "204",
      folio_status: "Open",
      bill_to_name: null,
    },
  ],
  Approved: [
    {
      name: "ALW-00009",
      serial: "ALW-GK-26-00009",
      folio: "FOL-2026-00009",
      amount: 12.345,
      reason: "Service recovery",
      status: "Approved",
      requested_by: "desk@alpha.ug",
      requested_on: "2026-11-24 14:10:00",
      channel: "Desk",
      decided_by: "finance@alpha.ug",
      decided_by_name: "Farah Finance",
      decided_by_title: "Finance Controller",
      decided_on: "2026-11-24 14:25:00",
      decision_note: null,
      guest_name: "Nasser Al-Sabah",
      room: "305",
      folio_status: "Open",
      bill_to_name: null,
    },
  ],
  Rejected: [
    {
      name: "ALW-00008",
      serial: null,
      folio: "FOL-2026-00008",
      amount: 75.5,
      reason: "Unverified mini-bar dispute",
      status: "Rejected",
      requested_by: "desk@alpha.ug",
      requested_on: "2026-11-23 11:00:00",
      channel: "Desk",
      decided_by: "finance@alpha.ug",
      decided_by_name: "Farah Finance",
      decided_on: "2026-11-23 11:15:00",
      decision_note: "Signed mini-bar chit on file",
      guest_name: "Claire Martin",
      room: "102",
      folio_status: "Open",
      bill_to_name: null,
    },
  ],
}

describe("P53 AllowanceApprovals audit view & Approvals Inbox convergence", () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(() => {
    ;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true
    host = document.createElement("div")
    document.body.appendChild(host)
    root = createRoot(host)
    setLang("en")
    rpc.mockReset()
    rpc.mockImplementation((method: string, params: Record<string, unknown>) => {
      if (method === "kamra.api.allowance_requests") {
        const st = String(params?.status ?? "Pending") as keyof typeof SAMPLE_ROWS
        return Promise.resolve({ requests: SAMPLE_ROWS[st] ?? [], can_decide: true })
      }
      if (method === "kamra.api.property_locale") {
        return Promise.resolve({
          currency: "UGX",
          currency_symbol: "UGX ",
          locale: "en-UG",
          decimals: 0,
          currency_decimals: { UGX: 0, USD: 2, KWD: 3 },
        })
      }
      return Promise.resolve({})
    })
  })

  afterEach(async () => {
    await act(async () => {
      root.unmount()
    })
    host.remove()
    delete (window as Window & { kamra_approvals_inbox_url?: string }).kamra_approvals_inbox_url
  })

  async function renderScreen() {
    await act(async () => {
      root.render(
        <MemoryRouter>
          <AllowanceApprovals />
        </MemoryRouter>,
      )
    })
    await act(async () => {
      await Promise.resolve()
    })
  }

  it("renders prominent Open in Approvals Inbox button and removes inline PIN approval controls", async () => {
    adoptUiLocale({ currency: "UGX", currency_symbol: "UGX ", locale: "en-UG", decimals: 0 })
    const nav = vi.fn()
    ;(window as Window & { __p53_assign?: (url: string) => void }).__p53_assign = nav
    const origLocation = window.location
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...origLocation, assign: nav },
    })
    try {
      await renderScreen()

      const inboxButtons = [...host.querySelectorAll("button")].filter((b) =>
        b.textContent?.includes("Open in Approvals Inbox"),
      )
      expect(inboxButtons.length).toBeGreaterThanOrEqual(1)

      // Clicking the button opens the central Approvals Inbox route
      await act(async () => {
        inboxButtons[0].click()
      })
      expect(nav).toHaveBeenCalledWith("/app/workflow-action")

      // No inline PIN password inputs on the lightweight audit screen
      expect(host.querySelectorAll('input[type="password"]').length).toBe(0)
      // No /app href attribute that would fail white-label-routes.mjs
      const appHrefs = [...host.querySelectorAll("a[href]")].filter((a) =>
        /^\/app(?:[/?#]|$)/i.test(a.getAttribute("href") ?? ""),
      )
      expect(appHrefs).toEqual([])
      // Audit row renders UGX 0dp cleanly without .00
      expect(host.textContent).toContain("UGX 150,000")
      expect(host.textContent).not.toContain("150,000.00")
      expect(host.textContent).toContain("Late check-in compensation")
      expect(host.textContent).toContain("Amina Okello")
      // Rendered DOM contains zero vendor / SAP / ERPNext / Frappe / Kamra text
      expect(host.textContent).not.toMatch(/(?<![a-z0-9])(?:SAP|ERPNext|Frappe|Kamra|URY|Tridz|BuildSuite)(?![a-z0-9])/i)
    } finally {
      Object.defineProperty(window, "location", { configurable: true, value: origLocation })
    }
  })

  it("keeps the allowance decision on its own card in a mixed inbox", async () => {
    const original = rpc.getMockImplementation()!
    rpc.mockImplementation((method, params) => method === "kamra.api.allowance_requests"
      ? Promise.resolve({ requests: SAMPLE_ROWS.Pending, refunds: [{ name: "PE-MIXED", folio: "F-2",
        workflow_state: "Pending Approval", currency: "USD", amount: 10, actions: ["Release"] }] })
      : original(method, params))
    await renderScreen()
    const cards = [...host.querySelectorAll("article")]
    const allowance = cards.find(card => card.textContent?.includes("Late check-in compensation"))
    const refund = cards.find(card => card.textContent?.includes("PE-MIXED"))
    expect(allowance?.querySelector("button")?.textContent).toContain("Open in Approvals Inbox")
    expect(refund?.querySelector("button")?.textContent).toBe("Release")
    expect(refund?.textContent).not.toContain("Open in Approvals Inbox")
    expect(refund?.querySelector('a[href^="/app/"]')).toBeNull()
  })

  it("formats 3dp KWD and 2dp USD dynamically across tabs and preserves audit details", async () => {
    adoptUiLocale({
      currency: "KWD",
      currency_symbol: "KWD ",
      locale: "en-KW",
      decimals: 3,
      currency_decimals: { KWD: 3, UGX: 0, USD: 2 },
    })
    rpc.mockImplementation((method: string, params: Record<string, unknown>) => {
      if (method === "kamra.api.allowance_requests") {
        const st = String(params?.status ?? "Pending") as keyof typeof SAMPLE_ROWS
        return Promise.resolve({ requests: SAMPLE_ROWS[st] ?? [], can_decide: true })
      }
      if (method === "kamra.api.property_locale") {
        return Promise.resolve({
          currency: "KWD",
          currency_symbol: "KWD ",
          locale: "en-KW",
          decimals: 3,
          currency_decimals: { KWD: 3, UGX: 0, USD: 2 },
        })
      }
      return Promise.resolve({})
    })

    await renderScreen()
    const approvedTab = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Approved")
    expect(approvedTab).toBeTruthy()
    await act(async () => {
      approvedTab!.click()
    })
    await act(async () => {
      await Promise.resolve()
    })

    expect(host.textContent).toContain("KWD 12.345")
    expect(host.textContent).toContain("ALW-GK-26-00009")
    expect(host.textContent).toContain("Farah Finance")

    // Switch to Rejected tab with 2dp USD
    adoptUiLocale({
      currency: "USD",
      currency_symbol: "$",
      locale: "en-GB",
      decimals: 2,
      currency_decimals: { KWD: 3, UGX: 0, USD: 2 },
    })
    const rejectedTab = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Rejected")
    expect(rejectedTab).toBeTruthy()
    await act(async () => {
      rejectedTab!.click()
    })
    await act(async () => {
      await Promise.resolve()
    })

    expect(host.textContent).toContain("$75.50")
    expect(host.textContent).toContain("Signed mini-bar chit on file")
  })

  it("enforces 100% Maximus white-label, dark mode parity, and RTL logical CSS on AllowanceApprovals.tsx", () => {
    const src = fs.readFileSync(SCREEN_PATH, "utf8")
    const withoutApiIds = src.replace(/\bkamra\.api\.[a-z_]+\b/g, "").replace(/\bkamra_approvals_inbox_url\b/g, "")
    // Zero vendor or SAP/ERPNext/Frappe/Kamra strings in UI prose or comments
    expect(withoutApiIds).not.toMatch(/(?<![a-z0-9])(?:SAP|ERPNext|Frappe|Kamra|URY|Tridz|BuildSuite)(?![a-z0-9])/i)
    // Uses fmtMoney for dynamic 0/2/3dp formatting
    expect(src).toContain("fmtMoney")
    // Shared semantic colors resolve for both schemes.
    expect(src).toMatch(/\bbg-surface\b/)
    expect(src).toMatch(/\btext-(?:accent-ink|accent-text)\b/)
    expect(src).not.toMatch(/\b(?:bg|text|border)-(?:white|zinc-\d+|brand-\d+)\b/)
    // Uses logical RTL utilities, never physical ml-/mr-/pl-/pr-/text-left/text-right
    expect(src).not.toMatch(/\b(?:ml|mr|pl|pr)-\d|\btext-(?:left|right)\b|\bborder-[lr]-/)
    expect(src).toMatch(/\b(?:ms|me|ps|pe|text-start|border-s)-/)
  })

  it("renders French and Arabic translations cleanly for Open in Approvals Inbox", async () => {
    adoptUiLocale({ currency: "UGX", currency_symbol: "UGX ", locale: "en-UG", decimals: 0 })
    await ensureDictionary("fr")
    setLang("fr")
    await renderScreen()
    expect(host.textContent).not.toContain("Open in Approvals Inbox")
    expect(host.textContent).toMatch(/boîte des approbations|approbations/i)

    await ensureDictionary("ar")
    setLang("ar")
    await renderScreen()
    expect(host.textContent).not.toContain("Open in Approvals Inbox")
    expect(host.textContent).toMatch(/الموافقات/)
  })

  const SELF_NOTE = "You requested this allowance; another manager must approve it."
  const CAP_NOTE = "Above the no-PIN limit — enter your PIN to approve."
  const INBOX = "Open in Approvals Inbox"
  const NO_PIN = { has_workflow: false, pin_required: false, pin_reason: "policy_off", self_requested: false, can_decide_row: true }

  async function renderPending(row: Record<string, unknown>, response: Record<string, unknown> = {}, decide?: () => Promise<unknown>) {
    const original = rpc.getMockImplementation()!
    rpc.mockImplementation((method: string, params: Record<string, unknown>) => {
      if (method === "kamra.api.allowance_requests")
        return Promise.resolve({ requests: [{ ...SAMPLE_ROWS.Pending[0], ...row }], can_decide: true, ...response })
      if (method === "kamra.api.decide_allowance") return decide ? decide() : Promise.resolve({ ok: true })
      return original(method, params)
    })
    await renderScreen()
  }
  const card = () => host.querySelector("article")!
  const labels = () => [...card().querySelectorAll("button")].map((node) => node.textContent?.trim())
  const button = (label: string) => {
    expect(labels(), "actions on the request").toContain(label)
    return [...card().querySelectorAll("button")].find((node) => node.textContent?.trim() === label)!
  }
  const click = (label: string) => act(async () => { button(label).click() })
  const passwords = () => host.querySelectorAll<HTMLInputElement>('input[type="password"]')
  const called = (method: string) => rpc.mock.calls.filter(([name]) => name === method).map(([, params]) => params)
  async function type(input: HTMLInputElement, value: string) {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!
    await act(async () => {
      setter.call(input, value)
      input.dispatchEvent(new Event("input", { bubbles: true }))
    })
  }

  it("adds one-click Approve and Reject beside the inbox while a workflow is active", async () => {
    await renderPending({ ...NO_PIN, has_workflow: true, pin_reason: "not_needed" }, { has_workflow: true })
    expect(labels()).toEqual([INBOX, "Approve", "Reject"])
    expect(passwords().length).toBe(0)
    const reads = called("kamra.api.allowance_requests").length
    await click("Approve")
    expect(called("kamra.api.decide_allowance")).toStrictEqual([{ allowance_request: "ALW-00010", approve: 1 }])
    expect(called("kamra.api.allowance_requests").length).toBe(reads + 1)
  })

  it("approves without a PIN and without an inbox link where no workflow is active", async () => {
    await renderPending(NO_PIN, { has_workflow: false })
    expect(labels()).toEqual(["Approve", "Reject"])
    expect(card().textContent).not.toContain("Pending workflow approval")
    expect(passwords().length).toBe(0)
    await click("Approve")
    expect(called("kamra.api.decide_allowance")).toStrictEqual([{ allowance_request: "ALW-00010", approve: 1 }])
  })

  it("rejects only with a reason and reloads the list", async () => {
    await renderPending(NO_PIN, { has_workflow: false })
    await click("Reject")
    const note = card().querySelector<HTMLInputElement>("input")!
    expect(note.type).not.toBe("password")
    expect(button("Reject").disabled).toBe(true)
    await type(note, "  Signed chit on file ")
    const reads = called("kamra.api.allowance_requests").length
    await click("Reject")
    expect(called("kamra.api.decide_allowance")).toStrictEqual([
      { allowance_request: "ALW-00010", approve: 0, note: "Signed chit on file" },
    ])
    expect(called("kamra.api.allowance_requests").length).toBe(reads + 1)
  })

  it("asks for a PIN only after Approve is clicked, and says why above the limit", async () => {
    await renderPending({ ...NO_PIN, pin_required: true, pin_reason: "doa_cap" }, { has_workflow: false })
    expect(passwords().length).toBe(0)
    expect(labels()).toEqual(["Approve", "Reject"])
    await click("Approve")
    expect(called("kamra.api.decide_allowance")).toEqual([])
    expect(passwords().length).toBe(1)
    expect(card().textContent).toContain(CAP_NOTE)
    expect(button("Approve").disabled).toBe(true)
    await type(passwords()[0], "2468")
    await click("Approve")
    expect(called("kamra.api.decide_allowance")).toStrictEqual([{ allowance_request: "ALW-00010", approve: 1, pin: "2468" }])
    expect(passwords().length).toBe(0)
  })

  it("shows a refused decision as an alert, drops the PIN and reloads the list", async () => {
    await renderPending({ ...NO_PIN, pin_required: true, pin_reason: "policy_on" }, { has_workflow: false },
      () => Promise.reject(new Error("Wrong cashier PIN.")))
    await click("Approve")
    expect(card().textContent).not.toContain(CAP_NOTE)
    await type(passwords()[0], "0000")
    const reads = called("kamra.api.allowance_requests").length
    await click("Approve")
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("Wrong cashier PIN.")
    expect(called("kamra.api.allowance_requests").length).toBe(reads + 1)
    expect([...passwords()].map((input) => input.value).join("")).toBe("")
  })

  it("tells the maker another manager must approve, with or without a workflow", async () => {
    const own = { ...NO_PIN, self_requested: true, can_decide_row: false }
    await renderPending(own, { has_workflow: false })
    expect(card().textContent).toContain(SELF_NOTE)
    expect(labels()).toEqual([])

    await act(async () => root.unmount())
    root = createRoot(host)
    await renderPending({ ...own, has_workflow: true }, { has_workflow: true })
    expect(card().textContent).toContain(SELF_NOTE)
    expect(labels()).toEqual([INBOX])
  })

  it("shows staff who cannot decide that a manager is still to approve", async () => {
    await renderPending({ ...NO_PIN, can_decide_row: false }, { has_workflow: false, can_decide: false })
    expect(card().textContent).toContain("Waiting for a manager's approval")
    expect(labels()).toEqual([])
  })

  it("lets a settled bill's request be rejected but not approved", async () => {
    await renderPending({ ...NO_PIN, folio_status: "Closed" }, { has_workflow: false })
    expect(card().textContent).toContain("This bill is settled now.")
    expect(button("Approve").disabled).toBe(true)
    expect(button("Reject").disabled).toBe(false)
  })

  const BANNER_INBOX = "Back-office allowance decisions are handled in Approvals Inbox"
  const BANNER_DIRECT = "Managers approve or reject allowances here or on the guest's bill. Nobody approves their own request."

  it("takes the cashier PIN with a rejection where the property asks for one", async () => {
    await renderPending(NO_PIN, { has_workflow: false, require_cashier_pin: true })
    expect(passwords().length).toBe(0)
    await click("Reject")
    expect(passwords().length, "PIN beside the reason").toBe(1)
    expect(passwords()[0].getAttribute("aria-label")).toBe("Your PIN")
    await type(card().querySelector<HTMLInputElement>("input:not([type='password'])")!, "Signed chit on file")
    expect(button("Reject").disabled).toBe(true)
    await type(passwords()[0], "24a68")
    await click("Reject")
    expect(called("kamra.api.decide_allowance")).toStrictEqual([
      { allowance_request: "ALW-00010", approve: 0, note: "Signed chit on file", pin: "2468" },
    ])
    expect(passwords().length).toBe(0)
  })

  it("keeps the reason and asks again when the rejection PIN is wrong", async () => {
    await renderPending(NO_PIN, { has_workflow: false, require_cashier_pin: true },
      () => Promise.reject(new Error("Wrong cashier PIN.")))
    await click("Reject")
    await type(card().querySelector<HTMLInputElement>("input:not([type='password'])")!, "Signed chit on file")
    expect(passwords().length, "PIN beside the reason").toBe(1)
    await type(passwords()[0], "0000")
    await click("Reject")
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("Wrong cashier PIN.")
    expect(card().querySelector<HTMLInputElement>("input:not([type='password'])")!.value).toBe("Signed chit on file")
    expect(passwords()[0].value).toBe("")
    expect(button("Reject").disabled).toBe(true)
  })

  it("asks for a rejection PIN only where no workflow decides and the property wants one", async () => {
    const asked: Record<string, number> = {}
    for (const [name, hasWorkflow, required] of [
      ["direct, PIN on", false, true], ["direct, PIN off", false, false], ["workflow, PIN on", true, true],
    ] as const) {
      await renderPending({ ...NO_PIN, has_workflow: hasWorkflow }, { has_workflow: hasWorkflow, require_cashier_pin: required })
      await click("Reject")
      asked[name] = passwords().length
      await act(async () => root.unmount())
      root = createRoot(host)
    }
    expect(asked).toEqual({ "direct, PIN on": 1, "direct, PIN off": 0, "workflow, PIN on": 0 })
  })

  it("explains direct approval, without naming the inbox, where no workflow is active", async () => {
    await renderPending(NO_PIN, { has_workflow: false })
    expect(host.textContent).toContain(BANNER_DIRECT)
    expect(host.textContent).not.toContain("Approvals Inbox")

    await act(async () => root.unmount())
    root = createRoot(host)
    await renderPending({ ...NO_PIN, has_workflow: true, pin_reason: "not_needed" }, { has_workflow: true })
    expect(host.textContent).toContain(BANNER_INBOX)
    expect(host.textContent).not.toContain(BANNER_DIRECT)
  })

  it("does not name the inbox before the server says whether a workflow is active", async () => {
    let answer: (value: unknown) => void = () => {}
    rpc.mockImplementation((method: string) => method === "kamra.api.allowance_requests"
      ? new Promise((resolve) => { answer = resolve })
      : Promise.resolve({}))
    await renderScreen()
    expect(host.textContent).toContain("Loading…")
    expect(host.textContent).not.toContain("Approvals Inbox")
    // a server that does not say keeps the inbox wording
    await act(async () => answer({ requests: [], can_decide: true }))
    expect(host.textContent).toContain(BANNER_INBOX)
  })

  it("ships the new wording in every language", () => {
    const i18n = path.join(FRONTEND_ROOT, "src/i18n")
    const catalog = fs.readFileSync(path.join(i18n, "catalog.csv"), "utf8")
    for (const key of [SELF_NOTE, CAP_NOTE, BANNER_DIRECT, "Void at outlet POS or post allowance"]) {
      expect(catalog.includes(`\n${key},`), `catalog: ${key}`).toBe(true)
      for (const locale of ["ar", "de", "es", "fil", "fr", "id", "pt", "zh-CN"]) {
        const dictionary = JSON.parse(fs.readFileSync(path.join(i18n, `locales/${locale}.json`), "utf8"))
        expect(dictionary[key], `${locale}: ${key}`).toBeTruthy()
        expect(dictionary[key], `${locale}: ${key}`).not.toBe(key)
      }
    }
  })
})
