// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { expect, it, vi } from "vitest"
import { BillingActions } from "../src/components/BillingOutput"
import { call } from "../src/lib/api"

vi.mock("../src/lib/api", () => ({call: vi.fn(), postRaw: vi.fn(), serverError: String}))
vi.mock("../src/lib/i18n", () => ({useT: () => ({t: (s: string) => s})}))

it("emails a credit note only to its selected recipients and shows excluded addresses", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const open = vi.spyOn(window, "open")
  const host = document.createElement("div")
  const root = createRoot(host)
  const button = (label: string) => [...host.querySelectorAll("button")].find(b => b.textContent === label)!
  const doc = {doctype: "Sales Invoice" as const, name: "CN", recipients: ["a@example.org", "b@example.org"]}
  vi.mocked(call).mockResolvedValue({sent_to: ["a@example.org"], not_sent_to: ["b@example.org"]})
  try {
    await act(async () => root.render(<BillingActions folio="F" mode="credit" documents={[doc]} />))
    expect(button("Email")).toBeDefined()
    await act(async () => button("Email").click())
    const input = host.querySelector("input")!
    expect(input.value).toBe(doc.recipients.join(", "))
    const change = (value: string) => act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value)
      input.dispatchEvent(new Event("input", {bubbles:true}))
    })
    await change("  ")
    expect(button("Send").disabled).toBe(true)
    await change(doc.recipients.join(", "))
    await act(async () => button("Send").click())
    expect(open).not.toHaveBeenCalled()
    expect(host.querySelector('[role="status"]')?.textContent).toMatch(/Queued.*a@example.org.*Not sent.*b@example.org/)
  } finally { await act(async () => root.unmount()); open.mockRestore(); vi.unstubAllGlobals() }
})
