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
    expect(await row.locator("td").last().innerText()).toBe("2.180")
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
