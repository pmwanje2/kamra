import { it, expect } from "vitest"
import { chromium } from "playwright"
import { renderToStaticMarkup } from "react-dom/server"
import { execFileSync } from "node:child_process"
import css from "../src/index.css?inline"
import { StructuredPack } from "../src/screens/AuditPack"

it("R24 prints the saved outlet, folds an empty manager sheet and numbers mixed-size A4 pages", async () => {
  const pack = {version:2, currency:"USD", room_charges:[{room:"Suite 204",standard_rate:250}],
    pos_audit:{outlets:[{name:"Grill Room",outlet:"Grill",total:100847.46,tax:18152.54,gross_total:119000}],
      payments_by_mode:[["Card",5000],["Cash",5000],["Direct Bill",109000]].map(([mode,amount])=>({outlet:"Grill",mode,amount}))},
    departmental_reconciliation:{status:"Balanced",lhs:119000,rhs:119000,variance:0}}
  const browser = await chromium.launch({executablePath:process.env.CHROMIUM})
  try {
    const page = await browser.newPage()
    await page.setContent(renderToStaticMarkup(<StructuredPack p={pack} printedBy="R24 Auditor"/>))
    await page.addStyleTag({ content: css })
    const pdf = await page.pdf({preferCSSPageSize:true})
    const pages = execFileSync("pdftotext",["-layout","-","-"],{input:pdf,encoding:"utf8"}).trimEnd().split("\f")
    expect(pages).toHaveLength(3)
    const info = execFileSync("pdfinfo",["-f","1","-l","3","-"],{input:pdf,encoding:"utf8"})
    for (const [i, body] of pages.entries()) {
      expect(body).toContain(["Suite 204","Grill Room","Balanced"][i])
      expect(body).toMatch(new RegExp(`Page ${i+1} of 3`))
      expect(body).toMatch(/Printed on .+ by R24 Auditor/)
      const size = info.match(new RegExp(`Page\\s+${i+1} size:\\s+([\\d.]+) x ([\\d.]+)`))
      const [w,h] = i === 1 ? [842,595] : [595,842]
      expect(Math.abs(Number(size?.[1])-w)).toBeLessThan(2)
      expect(Math.abs(Number(size?.[2])-h)).toBeLessThan(2)
    }
    expect(pages[0]).toContain("Nil activity")
    for (const value of ["100,847.46","18,152.54","119,000.00","5,000.00","109,000.00"]) expect(pages[1]).toContain(value)
    console.info(info.split("\n").filter(line=>/Page\s+\d+ size/.test(line)).join("\n"))
    const rows = Array.from({length:10}, (_, i) => ({name:"Overflow-" + i, balance:250}))
    await page.setContent(renderToStaticMarkup(<StructuredPack p={{currency:"USD",checked_out_settlements:rows}} printedBy="R24 Auditor"/>))
    await page.addStyleTag({ content: css })
    // Tall records force the room-charge table to continue across ten physical pages.
    await page.addStyleTag({ content: ".structured-sheet tbody tr {height:155mm}" })
    const overflow = await page.pdf({preferCSSPageSize:true})
    const bodies = execFileSync("pdftotext", ["-layout","-","-"], {input:overflow,encoding:"utf8"}).trimEnd().split("\f")
    expect(bodies).toHaveLength(10)
    bodies.forEach((body, i) => {
      expect(body).toContain("Overflow-" + i)
      expect(body).toContain("Page " + (i+1) + " of 10")
    })
  } finally { await browser.close() }
}, 120_000)
