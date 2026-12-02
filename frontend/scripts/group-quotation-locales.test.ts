import { readFileSync } from "node:fs"
import { expect, it } from "vitest"

const keys = [
  "On a paired station, use your local username and password. For single sign-on, use your hotel’s central sign-in page.",
  "included", "Room subtotal", "{tax} on room levy", "Cancel group", "Cancel this empty group?", "Group cancelled.",
  "Cleaning fee", "Cleaning fee per room", "{tax} on cleaning fee",
  "The group remains open. Settle or refund the group bill and close it before cancelling the group.",
]

it.each(["ar", "de", "es", "fil", "fr", "id", "pt", "zh-CN"])("translates group and station messages into %s", lang => {
  const catalog = JSON.parse(readFileSync(new URL(`../src/i18n/locales/${lang}.json`, import.meta.url), "utf8"))
  for (const key of keys) {
    expect(catalog[key], key).toBeTruthy()
    expect(catalog[key], key).not.toBe(key)
    expect(catalog[key].match(/\{\w+\}/g) ?? []).toEqual(key.match(/\{\w+\}/g) ?? [])
  }
})
