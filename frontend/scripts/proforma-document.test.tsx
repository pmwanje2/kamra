// @vitest-environment jsdom
import { renderToStaticMarkup } from "react-dom/server"
import { act } from "react"
import { createRoot } from "react-dom/client"
import { call } from "../src/lib/api"
import { expect, it, vi } from "vitest"

it.each([[80, "Estimated balance due"], [-15, "Credit on stay"]] as const)("prints the estimate at balance %s", async (balance, label) => {
  const { ProformaDocument } = await import("../src/components/ProformaDocument")
  const invoice = {
    folio: { name: "FOLIO-2026-00003", payments_total: 20 }, guest: { name: "A Guest" },
    stay: { room: "102", room_type: "Suite", reservation: "RES-1", nights: 2, check_in: "2026-12-01", check_out: "2026-12-03" },
    property: { legal_name: "Hotel Ltd", address: "Hill Road", gstin: "TIN123", currency: "UGX" },
    projected_lines: [{ description: "Suite night", total: 100 }], lines: [],
    payments: [{ mode: "Bank", mode_label: "Transfer", reference: "CUSTOMER123", payment_entry: "PE-7", amount: 20, posting_date: "2026-12-01" }],
    estimate: { grand_total: 100, balance }, tax_display: { inclusive: true, amount: 15, label: "VAT" },
  }
  const html = renderToStaticMarkup(<ProformaDocument payload={{ proforma: "PF-FOLIO-2026-00003-01", invoice, issued_on: "2026-12-01" }} />)
  for (const value of ["Hotel Ltd", "Hill Road", "TIN123", "PF-FOLIO-2026-00003-01", "Suite night",
    "Deposits and payments received", "Transfer", "CUSTOMER123", "PE-7", "Estimated total", "of which VAT ≈",
    "Less received", label, "Pro forma – estimate only, not a tax invoice. The tax invoice is issued at check-out."]) expect(html).toContain(value)
  expect(html).not.toMatch(/ORIGINAL|COPY \d+/)
  expect(html).not.toContain("VAT UGX 0")
  expect(html).not.toContain("-15")
})

vi.mock("../src/lib/api", async (original) => ({ ...await original<typeof import("../src/lib/api")>(), call: vi.fn() }))

it("downloads the issued PDF and reports email resend refusal", async () => {
  const { ProformaDocument } = await import("../src/components/ProformaDocument")
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  const root = createRoot(host)
  vi.mocked(call).mockRejectedValue({ status: 417, body: JSON.stringify({ exception: "ValidationError: Already emailed within 60 seconds" }) })
  try {
    await act(async () => root.render(<ProformaDocument payload={{ proforma: "PF-7", invoice: { can_deliver_proforma: true,
      property: {}, stay: {}, guest: { name: "Guest" }, folio: { name: "F", payments_total: 0, charges: [] },
      projected_lines: [], estimate: { balance: 0, grand_total: 0 },
    } }} />))
    expect(host.querySelector<HTMLAnchorElement>("a")?.href).toContain("download_proforma_pdf?proforma=PF-7")
    const email = [...host.querySelectorAll("button")].find(b => b.textContent === "Email")
    expect(email).toBeDefined()
    await act(async () => email!.click())
    expect(call).toHaveBeenCalledWith("kamra.api.email_proforma", { proforma: "PF-7" })
    expect(host.textContent).toContain("Already emailed within 60 seconds")
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})

const windowInvoice = {
  property: { name: "Hotel", currency: "UGX", currency_symbol: "UGX ", locale: "en-UG" },
  folio: { name: "F-7", payments_total: 99.75, charges: [] },
  stay: {}, guest: { name: "Stay Guest" }, projected_lines: [],
  payments: [{ row: "R-1", posting_date: "2026-12-01", amount: 99.75, mode: "Cash" }],
  estimate: { balance: 0.25, grand_total: 100 },
}

it("preserves recorded UGX receipts and outstanding fractions alongside whole totals", async () => {
  const { ProformaDocument } = await import("../src/components/ProformaDocument")
  const host = document.createElement("div")
  host.innerHTML = renderToStaticMarkup(<ProformaDocument payload={{ proforma: "PF-7", invoice: windowInvoice }} />)
  expect([...host.querySelectorAll("dd")].map(cell => cell.textContent)).toEqual(["UGX 100", "UGX 99.75", "UGX 0.25"])
  expect(host.querySelector("li")?.textContent).toContain("UGX 99.75")
})

it.each([["Billing Company", true], ["Stay Guest", false]])("addresses the estimate to %s", async (name, separateGuest) => {
  const { ProformaDocument } = await import("../src/components/ProformaDocument")
  const invoice = { ...windowInvoice, bill_to: { name } }
  const host = document.createElement("div")
  host.innerHTML = renderToStaticMarkup(<ProformaDocument payload={{ proforma: "PF-7", invoice }} />)
  const addressee = host.querySelector("section")?.textContent
  expect(addressee).toContain(`Bill to: ${name}`)
  expect(addressee?.includes("Guest: Stay Guest")).toBe(separateGuest)
  expect(addressee?.match(/Stay Guest/g)).toHaveLength(1)
})

it.each([["UGX", "0.125"], ["USD", "0.13"], ["KWD", "0.125"]])("uses the saved credit and %s precision", async (currency, expected) => {
  const { ProformaDocument } = await import("../src/components/ProformaDocument")
  const invoice = { ...windowInvoice, property: { name: "Hotel", currency, currency_symbol: currency + " ", locale: "en-GB" },
    estimate: { balance: -0.125, grand_total: 0 } }
  const host = document.createElement("div")
  host.innerHTML = renderToStaticMarkup(<ProformaDocument payload={{ proforma: "PF-7", invoice }} />)
  expect(host.querySelector("dd:last-child")?.textContent).toBe(currency + " " + expected)
})
