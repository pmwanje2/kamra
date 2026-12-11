import { it, expect, describe } from "vitest"
import { chromium, type Browser } from "playwright"
import { renderToStaticMarkup } from "react-dom/server"
import { execFileSync } from "node:child_process"
import css from "../src/index.css?inline"
import { StructuredPack } from "../src/screens/AuditPack"

type PrintModule = typeof import("../src/lib/print")

async function loadPrintLib(): Promise<PrintModule | null> {
  try {
    return await import("../src/lib/print")
  } catch {
    return null
  }
}

function pdfSizes(pdf: Buffer, count: number): Array<[number, number]> {
  const info = execFileSync("pdfinfo", ["-f", "1", "-l", String(count), "-"], { input: pdf, encoding: "utf8" })
  const out: Array<[number, number]> = []
  for (let i = 1; i <= count; i++) {
    const match = info.match(new RegExp(`Page\\s+${i} size:\\s+([\\d.]+) x ([\\d.]+)`))
    expect(match, `missing pdfinfo size for page ${i}`).not.toBeNull()
    out.push([Number(match![1]), Number(match![2])])
  }
  return out
}

function pdfPages(pdf: Buffer): string[] {
  return execFileSync("pdftotext", ["-layout", "-", "-"], { input: pdf, encoding: "utf8" }).trimEnd().split("\f")
}

function expectSize(actual: [number, number], expected: [number, number], label: string) {
  expect(Math.abs(actual[0] - expected[0]), `${label} width ${actual[0]} vs ${expected[0]}`).toBeLessThan(2)
  expect(Math.abs(actual[1] - expected[1]), `${label} height ${actual[1]} vs ${expected[1]}`).toBeLessThan(2)
}

async function renderPackPdf(
  browser: Browser,
  html: string,
  opts: {
    choice?: "auto" | "landscape" | "portrait"
    requirePrintLib?: boolean
    pdfOptions?: Parameters<Awaited<ReturnType<Browser["newPage"]>>["pdf"]>[0]
    extraCss?: string
  } = {},
) {
  const printLib = await loadPrintLib()
  if (opts.requirePrintLib) {
    expect(printLib, "frontend/src/lib/print.ts must exist").not.toBeNull()
  }
  const page = await browser.newPage()
  try {
    await page.setContent(html)
    await page.addStyleTag({ content: css })
    if (opts.extraCss) await page.addStyleTag({ content: opts.extraCss })
    if (printLib && opts.choice) {
      const width = await page.evaluate(() => {
        const sheets = [...document.querySelectorAll<HTMLElement>(".structured-sheet")]
        if (sheets.length > 0) {
          return sheets.some((el) => el.dataset.printWidth === "wide") ? "wide" : "narrow"
        }
        return "narrow"
      })
      const orientation = printLib.effectiveOrientation(opts.choice, width)
      const extra = printLib.orientationCss(orientation)
      if (extra) await page.addStyleTag({ content: extra })
    }
    const denseInfo = await page.evaluate(() => {
      const table = document.querySelector("table[data-dense]")
      return { hasDense: Boolean(table) }
    })
    await page.emulateMedia({ media: "print" })
    const denseFontPx = await page.evaluate(() => {
      const table = document.querySelector("table[data-dense]")
      return table ? parseFloat(getComputedStyle(table).fontSize) : null
    })
    const pdf = await page.pdf({ preferCSSPageSize: true, format: "A4", ...opts.pdfOptions })
    return { pdf, hasDense: denseInfo.hasDense, denseFontPx }
  } finally {
    await page.close()
  }
}

function tankhillCheckedOutRows(total = 40) {
  const base = [
    {
      name: "FOLIO-2026-02556",
      reservation: "RES-2026-01412",
      invoice_number: "ACC-SINV-2026-00045",
      room: "107",
      guest_name: "David Okello Kaggwa",
      arrival: "2026-12-08",
      departure: "2026-12-10",
      nights: 2,
      stay_type: "overnight",
      room_revenue: 1694915,
      room_revenue_base: 1694915,
      adjustment: 0,
      discount: 0,
      extras: 165000,
      tax: 305085,
      payment: 2165000,
      balance: 0,
    },
    {
      name: "FOLIO-2026-02785",
      reservation: "RES-2026-01418",
      invoice_number: "ACC-SINV-2026-00047",
      room: "108",
      guest_name: "Grace Nampomba",
      arrival: "2026-12-10",
      departure: "2026-12-10",
      nights: 0,
      stay_type: "day_use",
      room_revenue: 211864,
      room_revenue_base: 211864,
      adjustment: 0,
      discount: 0,
      extras: 0,
      tax: 38136,
      payment: 250000,
      balance: 0,
    },
  ]
  for (let i = base.length; i < total; i++) {
    base.push({
      name: `FOLIO-2026-${String(2800 + i).padStart(5, "0")}`,
      reservation: `RES-2026-${String(1420 + i).padStart(5, "0")}`,
      invoice_number: `ACC-SINV-2026-${String(48 + i).padStart(5, "0")}`,
      room: String(200 + (i % 40)),
      guest_name: `Guest ${i + 1} Hospitality`,
      arrival: "2026-12-09",
      departure: "2026-12-10",
      nights: 1,
      stay_type: "overnight",
      room_revenue: 423729,
      room_revenue_base: 423729,
      adjustment: 0,
      discount: 0,
      extras: 50000,
      tax: 76271,
      payment: 550000,
      balance: 0,
    })
  }
  return base
}

describe("K-PRINT-1 Audit Pack PDF orientation, typography & presentation", () => {
  it("R24 prints the full pack in Auto with every page landscape (842x595) and preserves page numbering", async () => {
    const pack = {
      version: 2,
      currency: "USD",
      room_charges: [{ room: "Suite 204", standard_rate: 250 }],
      pos_audit: {
        outlets: [{ name: "Grill Room", outlet: "Grill", total: 100847.46, tax: 18152.54, gross_total: 119000 }],
        payments_by_mode: [
          ["Card", 5000],
          ["Cash", 5000],
          ["Direct Bill", 109000],
        ].map(([mode, amount]) => ({ outlet: "Grill", mode, amount })),
      },
      departmental_reconciliation: { status: "Balanced", lhs: 119000, rhs: 119000, variance: 0 },
    }
    const browser = await chromium.launch({ executablePath: process.env.CHROMIUM })
    try {
      const html = renderToStaticMarkup(<StructuredPack p={pack} printedBy="R24 Auditor" />)
      const { pdf } = await renderPackPdf(browser, html, { choice: "auto" })
      const pages = pdfPages(pdf)
      expect(pages).toHaveLength(3)
      const sizes = pdfSizes(pdf, 3)
      for (const [i, body] of pages.entries()) {
        expect(body).toContain(["Suite 204", "Grill Room", "Balanced"][i])
        expect(body).toMatch(new RegExp(`Page ${i + 1} of 3`))
        expect(body).toMatch(/Printed on .+ by R24 Auditor/)
        // Deliberate R24 update (T1/T2): full pack contains wide sheets so Auto prints every page landscape.
        expectSize(sizes[i], [842, 595], `page ${i + 1}`)
      }
      expect(pages[0]).toContain("Nil activity")
      for (const value of ["100,847.46", "18,152.54", "119,000.00", "5,000.00", "109,000.00"]) {
        expect(pages[1]).toContain(value)
      }

      const rows = Array.from({ length: 10 }, (_, i) => ({ name: "Overflow-" + i, balance: 250 }))
      const overflowHtml = renderToStaticMarkup(
        <StructuredPack p={{ currency: "USD", checked_out_settlements: rows }} printedBy="R24 Auditor" />,
      )
      const { pdf: overflow } = await renderPackPdf(browser, overflowHtml, {
        choice: "auto",
        extraCss: ".structured-sheet tbody tr {height:120mm}",
      })
      const bodies = pdfPages(overflow)
      expect(bodies).toHaveLength(10)
      bodies.forEach((body, i) => {
        expect(body).toContain("Overflow-" + i)
        expect(body).toContain("Page " + (i + 1) + " of 10")
      })
    } finally {
      await browser.close()
    }
  }, 120_000)

  it("keeps 16-column Checked-out folios Tankhill figures whole across 40 overflowing rows and repeats headers", async () => {
    const pack = {
      version: 3,
      currency: "UGX",
      property_name: "Tankhill Inn By SEB",
      business_date: "2026-12-10",
      checked_out_settlements: tankhillCheckedOutRows(40),
    }
    const browser = await chromium.launch({ executablePath: process.env.CHROMIUM })
    try {
      const html = renderToStaticMarkup(<StructuredPack p={pack} printedBy="Night Auditor" />)
      const { pdf, hasDense } = await renderPackPdf(browser, html, { choice: "auto" })
      const pages = pdfPages(pdf)
      expect(pages.length).toBeGreaterThanOrEqual(2)
      const allText = pages.join("\n")
      for (const fig of ["2,165,000", "250,000", "305,085", "38,136", "1,694,915", "211,864"]) {
        expect(allText, `figure ${fig} must stay whole without mid-digit line breaks`).toMatch(
          new RegExp(`(?<!\\d)${fig.replaceAll(",", ",")}(?!\\d)`),
        )
      }
      expect(allText).toContain("Day use")
      expect(pages[0], "header Invoice number on page 1").toContain("Invoice number")
      expect(pages[1], "header Invoice number repeated on page 2").toContain("Invoice number")
      expect(hasDense, "16-column Checked-out folios table must carry data-dense").toBe(true)
      const sizes = pdfSizes(pdf, pages.length)
      for (const [i, size] of sizes.entries()) {
        expectSize(size, [842, 595], `tankhill auto page ${i + 1}`)
      }
    } finally {
      await browser.close()
    }
  }, 120_000)

  it("prints explicit Portrait at 595x842 and keeps Tankhill figures whole in dense 8pt", async () => {
    const pack = {
      version: 3,
      currency: "UGX",
      property_name: "Tankhill Inn By SEB",
      business_date: "2026-12-10",
      checked_out_settlements: tankhillCheckedOutRows(6),
    }
    const browser = await chromium.launch({ executablePath: process.env.CHROMIUM })
    try {
      const html = renderToStaticMarkup(<StructuredPack p={pack} printedBy="Night Auditor" />)
      const { pdf, hasDense, denseFontPx } = await renderPackPdf(browser, html, {
        choice: "portrait",
        requirePrintLib: true,
      })
      const pages = pdfPages(pdf)
      expect(pages.length).toBeGreaterThanOrEqual(1)
      const sizes = pdfSizes(pdf, pages.length)
      for (const [i, size] of sizes.entries()) {
        expectSize(size, [595, 842], `explicit portrait page ${i + 1}`)
      }
      expect(hasDense).toBe(true)
      // 8pt = 8 * 96 / 72 = 10.6667px
      expect(denseFontPx).not.toBeNull()
      expect(Math.abs(denseFontPx! - (8 * 96) / 72)).toBeLessThan(0.5)
      const allText = pages.join("\n")
      for (const fig of ["2,165,000", "250,000", "305,085", "38,136"]) {
        expect(allText, `portrait figure ${fig} must stay whole`).toMatch(
          new RegExp(`(?<!\\d)${fig}(?!\\d)`),
        )
      }
    } finally {
      await browser.close()
    }
  }, 120_000)

  it("declares no @page size for narrow-only Manager's Report so Chromium landscape/portrait stays live", async () => {
    const pack = {
      version: 3,
      currency: "UGX",
      property_name: "Tankhill Inn By SEB",
      business_date: "2026-12-10",
      audit_report: {
        periods: [
          {
            pms_sales_by_type: [
              { type: "room", net: 1694915, vat: 305085, levy: 0, discount: 0, adjustment: 0, gross: 2000000 },
            ],
          },
        ],
      },
    }
    const browser = await chromium.launch({ executablePath: process.env.CHROMIUM })
    try {
      const html = renderToStaticMarkup(<StructuredPack p={pack} selected={2} printedBy="GM" />)
      const { pdf: landPdf } = await renderPackPdf(browser, html, {
        choice: "auto",
        pdfOptions: { preferCSSPageSize: true, format: "A4", landscape: true },
      })
      expectSize(pdfSizes(landPdf, 1)[0], [842, 595], "narrow Manager's Report with landscape:true")

      const { pdf: portPdf } = await renderPackPdf(browser, html, {
        choice: "auto",
        pdfOptions: { preferCSSPageSize: true, format: "A4", landscape: false },
      })
      expectSize(pdfSizes(portPdf, 1)[0], [595, 842], "narrow Manager's Report with landscape:false")

      // Plain document with global index.css also leaves the browser Layout picker live.
      const plainHtml = "<html><body><main><h1>Receipt</h1><p>Total 250,000</p></main></body></html>"
      const { pdf: plainLand } = await renderPackPdf(browser, plainHtml, {
        choice: "auto",
        pdfOptions: { preferCSSPageSize: true, format: "A4", landscape: true },
      })
      expectSize(pdfSizes(plainLand, 1)[0], [842, 595], "plain document with landscape:true")
      const { pdf: plainPort } = await renderPackPdf(browser, plainHtml, {
        choice: "auto",
        pdfOptions: { preferCSSPageSize: true, format: "A4", landscape: false },
      })
      expectSize(pdfSizes(plainPort, 1)[0], [595, 842], "plain document with landscape:false")
    } finally {
      await browser.close()
    }
  }, 120_000)

  it("prints 15-column Receipt detail and 13-column Reconciliation Proof landscape in Auto", async () => {
    const pack = {
      version: 3,
      currency: "UGX",
      property_name: "Tankhill Inn By SEB",
      business_date: "2026-12-10",
      receipt_detail: {
        receipts: [
          {
            posted_at: "2026-12-10 14:22",
            receipt: "FP-2026-00912",
            reference: "MM-778899",
            payment_kind: "Payment",
            session: "SESS-0041",
            folio: "FOLIO-2026-02556",
            room: "107",
            mode: "Mobile Money",
            currency: "UGX",
            fx_amount: 2165000,
            exchange_rate: 1,
            home_amount: 2165000,
            received_by: "Nampomba Grace",
            posted_by: "Kato Samuel",
            posting_date: "2026-12-10",
          },
        ],
      },
      departmental_reconciliation: {
        net: 1906779,
        tax: 343221,
        gross: 2250000,
        pass_through: 165000,
        lhs: 2415000,
        payments: 2415000,
        city_receipts: 0,
        city_transfers: 0,
        write_offs: 0,
        delta_g: 0,
        delta_a: 0,
        delta_x: 0,
        delta_d: 0,
        delta_k: 0,
        net_ledger_movement: 0,
        rhs: 2415000,
        variance: 0,
        status: "Balanced",
      },
    }
    const browser = await chromium.launch({ executablePath: process.env.CHROMIUM })
    try {
      const receiptHtml = renderToStaticMarkup(<StructuredPack p={pack} selected={0} printedBy="Night Auditor" />)
      const { pdf: receiptPdf, hasDense: receiptDense } = await renderPackPdf(browser, receiptHtml, { choice: "auto" })
      expectSize(pdfSizes(receiptPdf, 1)[0], [842, 595], "15-col Receipt detail (Night Audit)")
      expect(pdfPages(receiptPdf).join("\n")).toContain("2,165,000")
      expect(receiptDense).toBe(true)

      const reconHtml = renderToStaticMarkup(<StructuredPack p={pack} selected={3} printedBy="Night Auditor" />)
      const { pdf: reconPdf } = await renderPackPdf(browser, reconHtml, { choice: "auto" })
      expectSize(pdfSizes(reconPdf, 1)[0], [842, 595], "13-col Reconciliation Proof")
      expect(pdfPages(reconPdf).join("\n")).toContain("2,415,000")
    } finally {
      await browser.close()
    }
  }, 120_000)
})
