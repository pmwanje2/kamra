import { readFileSync } from "node:fs"
import { runInNewContext } from "node:vm"
import { expect, it, vi } from "vitest"

const script = readFileSync(new URL("../../kamra/kamra/doctype/folio/folio.js", import.meta.url), "utf8")

it.each([
  [{ pending: false, results: [{ status: "Rejected" }] }, "Rejected"],
  [{ pending: true, results: [{ pending: true }] }, "Pending"],
  [{ pending: false, results: [{ serial: "D1" }] }, "Posted"],
])("shows the Desk alert for the discount outcome %j", async (message, label) => {
  let dialog
  const on = vi.fn()
  const show_alert = vi.fn()
  class Dialog {
    constructor(options) { dialog = options }
    $wrapper = { on: vi.fn() }
    show() {}
    hide() {}
  }
  runInNewContext(script, {
    crypto, __: text => text,
    frappe: { ui: { form: { on }, Dialog }, call: async () => ({ message }), show_alert },
  })
  const [, form] = on.mock.calls[0]
  form.refresh({ is_new: () => false, doc: { name: "F1" },
    add_custom_button: (_, open) => open(), reload_doc: vi.fn() })
  await dialog.primary_action({ group: "Room" })
  expect(show_alert).toHaveBeenCalledWith(label)
})
