import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
const src = (file) =>
  readFileSync(new URL("../src/" + file, import.meta.url), "utf8")
for (const file of [
  "screens/FolioView.tsx",
  "components/BookingDialog.tsx",
  "components/DepositPanel.tsx",
]) {
  assert.ok(
    src(file).includes("<SettlementPreview"),
    `${file}: show the settlement before posting`,
  )
  assert.doesNotMatch(src(file), /exchange_rate:\s*(?:fx|rate)/)
}
const preview = src("components/SettlementPreview.tsx")
for (const label of [
  "Amount tendered",
  "Exchange rate",
  "Effective rate date",
  "Local equivalent",
  "Settled in full",
  "Remaining balance",
  "Credit on folio",
])
  assert.ok(preview.includes(label), label)
assert.ok(preview.includes("tariffDate("))
assert.ok(src("screens/FolioView.tsx").includes("<RowCorrection"))

const correction = src("components/RowCorrection.tsx")
assert.match(correction, /<button\s+[^>]*disabled=\{loading \|\| refundLocaleUnavailable\}[^>]*onClick=\{submit\}/s,
  "Confirm must explain missing inputs on click once the refund locale is ready")
assert.match(correction, /<select\s+[^>]*aria-label=\{t\("Supervisor user"\)\}/s,
  "Pick an eligible supervisor by name")
