#!/usr/bin/env node
/** M09: an "Agreed rate" action on the reservation screen (OPERA rate
 * override / negotiated rate for one stay). It previews with
 * rate_override_preview, shows the old rate, the new rate and the
 * difference per night plus the total, takes a Rate Change reason code,
 * asks a supervisor (Hotel Admin / Finance) for their PIN when the cut is
 * over the property's rate_override_limit_pct, then calls set_agreed_rate.
 * Only that stay changes; the rate card is never written. */
import assert from "node:assert/strict"
import fs from "node:fs"
import ts from "typescript"

const read = (rel) => fs.readFileSync(new URL(`../src/${rel}`, import.meta.url), "utf8")
const load = (rel) => {
  const code = ts.transpileModule(read(rel), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText
  const exports = {}
  const localRequire = (spec) => {
    if (spec === "./money") return load("lib/money.ts")
    if (spec === "./api") return { call: async () => ({}), getCurrentProperty: () => "" }
    if (spec === "./dir") return { adoptGuestLanguage: () => {}, applyEnabledLanguages: () => {}, getLang: () => "en" }
    if (spec === "react") return { useEffect: () => {}, useState: (v) => [v, () => {}] }
    throw new Error(`Unexpected require(${spec}) while loading ${rel}`)
  }
  new Function("exports", "require", code)(exports, localRequire)
  return exports
}

assert.ok(fs.existsSync(new URL("../src/lib/agreedRate.ts", import.meta.url)),
  "src/lib/agreedRate.ts holds the agreed-rate rules the panel uses")
const { agreedRateRows, agreedRateReady, discountReasonCodes, agreedRateReasonCodes } = load("lib/agreedRate.ts")

// per night: the rate the folio bills now, the agreed one and the difference
const preview = {
  current_amount: 2000, new_amount: 1500, difference: -500,
  current_nightly: 1000, agreed_rate: 750, reduction_pct: 25, limit_pct: 10,
  needs_supervisor: true, can_set_rate: false, raises: false, needs_confirmation: true,
  nights: [{ date: "2031-03-17", rate: 750 }, { date: "2031-03-18", rate: 750 }],
  supervisors: [{ user: "gm@x", full_name: "GM" }],
}
const nightly = [{ date: "2031-03-17", rate: 1000 }, { date: "2031-03-18", rate: 1000 }]
assert.deepEqual(agreedRateRows(nightly, preview), [
  { date: "2031-03-17", was: 1000, now: 750, diff: -250 },
  { date: "2031-03-18", was: 1000, now: 750, diff: -250 },
])
// a night the stay did not have before (no locked rate) compares with nothing
assert.deepEqual(agreedRateRows([], { ...preview, nights: [{ date: "2031-03-17", rate: 750 }] }),
  [{ date: "2031-03-17", was: 0, now: 750, diff: 750 }])

// what must be filled in before Save
const base = { preview, reasonCode: "RATE-PROMO", codeNeedsSupervisor: false, supervisor: "", pin: "" }
assert.equal(agreedRateReady({ ...base, preview: null }), false, "no preview yet")
assert.equal(agreedRateReady({ ...base, reasonCode: "" }), false, "a Rate Change reason code is required")
assert.equal(agreedRateReady(base), false, "over the limit: a supervisor and their PIN are required")
assert.equal(agreedRateReady({ ...base, supervisor: "gm@x" }), false, "the supervisor's PIN is required")
assert.equal(agreedRateReady({ ...base, supervisor: "gm@x", pin: "4321" }), true)
const within = { ...preview, needs_supervisor: false, reduction_pct: 5 }
assert.equal(agreedRateReady({ ...base, preview: within }), true, "within the limit: no supervisor")
assert.equal(agreedRateReady({ ...base, preview: within, codeNeedsSupervisor: true }), false,
  "a reason code that needs a supervisor asks for one too (RATE-MGR)")
assert.equal(agreedRateReady({ ...base, preview: { ...within, can_set_rate: true }, codeNeedsSupervisor: true }), true,
  "a Revenue Manager / Hotel Admin sets it on their own authority")
assert.equal(agreedRateReady({ ...base, preview: { ...within, raises: true } }), false,
  "the front desk never raises a rate")
assert.equal(agreedRateReady({ ...base, preview: { ...within, raises: true, can_set_rate: true } }), true,
  "a manager may raise it")
assert.equal(agreedRateReady({ ...base, preview: { ...within, raises: true, raise_allowed: true } }), true, "desk may raise within its limit")
assert.equal(agreedRateReady({ ...base, preview: { ...within, raises: true, raise_allowed: false } }), false, "desk cannot raise beyond its limit")

// the panel calls the two endpoints and sends every argument set_agreed_rate takes
const panel = read("components/AgreedRatePanel.tsx")
assert.ok(panel.includes('"kamra.api.rate_override_preview"'), "the panel previews with rate_override_preview")
assert.ok(panel.includes('"kamra.api.set_agreed_rate"'), "the panel saves with set_agreed_rate")
// one list_reason_codes request serves the discount and the agreed rate:
// the discount takes the Rate Change and Adjust codes, each once by name, in
// the server's order; the agreed rate takes the Rate Change codes among them
assert.equal(typeof discountReasonCodes, "function", "lib/agreedRate.ts exports discountReasonCodes")
assert.equal(typeof agreedRateReasonCodes, "function", "lib/agreedRate.ts exports agreedRateReasonCodes")
const code = (name, category) => ({ name, code: name, description: name, category, requires_supervisor: 0 })
const served = [code("RATE-PROMO", "Rate Change"), code("ADJ-RATE", "Adjust"), code("VOID-ERR", "Void"),
  code("RATE-MGR", "Rate Change"), code("RATE-PROMO", "Rate Change"), code("ADJ-RATE", "Adjust"),
  code("PAY-REFUND", "Refund")]
// the categories are the property's settings, sent by the server (R6)
const forDiscount = discountReasonCodes(served, ["Rate Change", "Adjust"])
assert.deepEqual(forDiscount.map((r) => r.name), ["RATE-PROMO", "ADJ-RATE", "RATE-MGR"],
  "the discount's categories only, each code once by name, in the server's order")
assert.deepEqual(agreedRateReasonCodes(served, ["Rate Change"]).map((r) => r.name), ["RATE-PROMO", "RATE-MGR"],
  "the agreed rate offers its own categories' codes, each once")
assert.deepEqual(agreedRateReasonCodes(served, ["Adjust"]).map((r) => r.name), ["ADJ-RATE"],
  "a property that sets other categories for the agreed rate gets those")
assert.deepEqual(discountReasonCodes(null, ["Rate Change", "Adjust"]), [], "no answer yet: no codes")
assert.deepEqual(discountReasonCodes(served.filter((r) => r.category === "Void"), ["Rate Change", "Adjust"]), [],
  "no usable code")
// the panel asks once, for every category, and keeps what these rules keep
assert.ok(panel.includes('"kamra.ledger.list_reason_codes", {}'), "one list_reason_codes request, every category")
assert.ok(panel.includes("discountReasonCodes(") && panel.includes("agreedRateReasonCodes("),
  "the panel filters the reason codes with the rules in lib/agreedRate.ts")
for (const arg of ["reason_code", "confirm_price", "supervisor", "pin"])
  assert.match(panel, new RegExp(`\\b${arg}\\b`), `set_agreed_rate gets ${arg}`)
assert.ok(panel.includes("agreedRateRows(") && panel.includes("agreedRateReady("),
  "the panel uses the rules in lib/agreedRate.ts")

const detail = read("screens/ReservationDetail.tsx")
assert.match(detail, /<AgreedRatePanel\b/, "ReservationDetail offers the Agreed rate action")

for (const language of ["ar", "es", "pt"]) {
  const dictionary = JSON.parse(read(`i18n/locales/${language}.json`))
  for (const key of ["Agreed rate", "A manager signs this off with their PIN.", "Save agreed rate"])
    assert.ok(dictionary[key]?.trim(), `${language}: translation for ${key}`)
}


assert.deepEqual(agreedRateRows([], { nights: [{ date: "2031-03-17", rate: 105 }],
  charged_nights: { nights: [{ date: "2031-03-17", charged: 99, new: 105, delta: 6, action: "adjust_today" }] } }),
  [{ date: "2031-03-17", was: 99, now: 105, diff: 6 }])
assert.equal(agreedRateReady({ ...base, preview: { ...within, can_set_rate: true, needs_credit_approval: true } }), false)

console.log("agreed-rate-check: ok")
