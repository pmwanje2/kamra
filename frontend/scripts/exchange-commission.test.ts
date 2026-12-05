import { readFileSync, readdirSync } from "node:fs"
import { expect, test } from "vitest"
import { fixturePage, settled, withFixture } from "./white-label-routes.mjs"

test("editing today's rates retains the commission and foreign transaction limit", async () => {
  await withFixture(async (browser, origin) => {
    const page = await fixturePage(browser, origin, "Hotel Admin", { width: 1024, height: 900 }, {
      "kamra.ledger.list_exchange_rates": { rates: [{ currency: "USD", buy_rate: 2.225, sell_rate: 3, service_tax_pct: 2, max_exchange: 100 }] },
      "kamra.ledger.exchange_history": { transactions: [] },
    })
    await settled(page, "/hotel/cashier/fx")
    await page.getByPlaceholder("CCY").fill("USD")
    expect(await page.getByPlaceholder("Buy", { exact: true }).inputValue()).toBe("2.225")
    expect(await page.getByLabel("Commission %").inputValue()).toBe("2")
    expect(await page.getByLabel("Transaction limit").inputValue()).toBe("100")
    await page.getByPlaceholder("Buy", { exact: true }).fill("2.3")
    const saved = page.waitForRequest(req => req.url().includes("kamra.ledger.upsert_exchange_rate"))
    await page.getByRole("button", { name: "Save", exact: true }).click()
    const args = (await saved).postDataJSON()
    expect(args.buy_rate).toBe(2.3)
    expect(args.service_tax_pct ?? 2).toBe(2)
    expect(args.max_exchange ?? 100).toBe(100)
    await page.context().close()
  })
}, 90000)

test("history shows the booked KWD net amount to three places", async () => {
  await withFixture(async (browser, origin) => {
    const page = await fixturePage(browser, origin, "Hotel Admin", { width: 1024, height: 900 }, {
      "kamra.api.property_locale": { currency: "KWD", locale: "en-GB" },
      "kamra.ledger.list_exchange_rates": { rates: [] },
      "kamra.ledger.exchange_history": { transactions: [{
        name: "EX1", direction: "Buy", currency: "USD", fx_amount: 1,
        local_amount: 2.225, exchange_rate: 2.225, net_rate: 2.1805, net_local: 2.180,
      }] },
    })
    await settled(page, "/hotel/cashier/fx")
    const row = page.getByRole("row").filter({ hasText: "1 USD" })
    await expect.poll(() => row.locator("td").last().innerText(), { timeout: 10000 }).toBe("2.180")
    await page.context().close()
  })
}, 90000)

test("all desk commission labels have catalog entries and locale translations", () => {
  const base = new URL("../src/i18n/", import.meta.url)
  const catalog = readFileSync(new URL("catalog.csv", base), "utf8")
  for (const key of ["Net Buy rate", "Net Sell rate", "Gross", "Commission %", "Transaction limit"]) {
    expect(catalog).toContain("\n" + key + ",")
    for (const file of readdirSync(new URL("locales/", base))) {
      const dict = JSON.parse(readFileSync(new URL("locales/" + file, base), "utf8"))
      expect(dict[key], file + " " + key).toBeTruthy()
    }
  }
})

test("two consecutive saves send only the latest edits and show the server values", async () => {
  await withFixture(async (browser, origin) => {
    let row = { currency: "USD", buy_rate: 3650, sell_rate: 3750, service_tax_pct: 2, max_exchange: 100, rate_date: "2031-03-12" }
    const page = await fixturePage(browser, origin, "Hotel Admin", { width: 1024, height: 900 }, {
      "kamra.ledger.exchange_history": { transactions: [] },
    })
    const writes: Record<string, unknown>[] = []
    await page.route("**/kamra.ledger.list_exchange_rates", route =>
      route.fulfill({ json: { message: { business_date: row.rate_date, rates: [row] } } }))
    await page.route("**/kamra.ledger.upsert_exchange_rate", route => {
      const args = route.request().postDataJSON()
      writes.push(args)
      row = { ...row, ...args }
      return route.fulfill({ json: { message: row } })
    })
    await settled(page, "/hotel/cashier/fx")
    await page.getByPlaceholder("CCY").fill("USD")
    const fee = page.getByLabel("Commission %")
    const limit = page.getByLabel("Transaction limit")
    const save = page.getByRole("button", { name: "Save", exact: true })
    await fee.fill("3")
    await limit.fill("500")
    await save.click()
    await expect.poll(() => writes.length).toBe(1)
    expect(writes[0]).toMatchObject({ service_tax_pct: 3, max_exchange: 500 })
    row = { ...row, service_tax_pct: 4, max_exchange: 550, sell_rate: 3770 }
    await page.getByPlaceholder("Buy", { exact: true }).fill("3660")
    await save.click()
    await expect.poll(() => writes.length).toBe(2)
    expect(writes[1]).toEqual({ property: "Fixture Hotel", currency: "USD", buy_rate: 3660 })
    await expect.poll(() => fee.inputValue()).toBe("4")
    expect(await limit.inputValue()).toBe("550")
    await page.context().close()
  })
}, 90000)

test("saving commission invalidates the old payout until the next calculation", async () => {
  await withFixture(async (browser, origin) => {
    let rate = { currency: "USD", buy_rate: 3650, sell_rate: 3750, service_tax_pct: 2, rate_date: "2031-03-12" }
    const page = await fixturePage(browser, origin, "Hotel Admin", { width: 1024, height: 900 }, {
      "kamra.api.property_locale": { currency: "UGX", locale: "en-GB" },
      "kamra.ledger.exchange_history": { transactions: [] },
    })
    await page.route("**/kamra.ledger.list_exchange_rates", route =>
      route.fulfill({ json: { message: { business_date: rate.rate_date, rates: [rate] } } }))
    await page.route("**/kamra.ledger.currency_calculator", route => {
      const fee = 365000 * rate.service_tax_pct / 100
      return route.fulfill({ json: { message: {
        direction: "Buy", currency: "USD", fx_amount: 100, net_rate: (365000 - fee) / 100,
        gross_local: 365000, commission_amount: fee, total: 365000 - fee,
      } } })
    })
    await page.route("**/kamra.ledger.upsert_exchange_rate", route => {
      rate = { ...rate, ...route.request().postDataJSON() }
      return route.fulfill({ json: { message: rate } })
    })
    await settled(page, "/hotel/cashier/fx")
    const calculate = page.getByRole("button", { name: "Calculate", exact: true })
    await calculate.click()
    const oldPayout = page.getByText("357,700 UGX", { exact: true })
    await oldPayout.waitFor()
    await page.getByPlaceholder("CCY").fill("USD")
    await page.getByLabel("Commission %").fill("4")
    await page.getByRole("button", { name: "Save", exact: true }).click()
    await expect.poll(() => oldPayout.count()).toBe(0)
    await calculate.click()
    await page.getByText("350,400 UGX", { exact: true }).waitFor()
    await page.context().close()
  })
}, 90000)
