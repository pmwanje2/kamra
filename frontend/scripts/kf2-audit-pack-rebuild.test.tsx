// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { AuditPackView } from "../src/screens/AuditPack"

const { auditPack, rebuildAuditPack } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { auditPack: vi.fn(), rebuildAuditPack: vi.fn() }
})
vi.mock("../src/lib/eod", async (original) => ({
  ...await original<typeof import("../src/lib/eod")>(), auditPack, rebuildAuditPack,
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ user: "Auditor" }) }))

const audit = "NA-123"
const response = { audit, run: { status: "Completed" }, has_pack: true, can_rebuild: true,
  pack: { version: 3, revision: 1, currency: "USD", reports: [] } }
const host = document.createElement("div")
let root: ReturnType<typeof createRoot>

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  root = createRoot(host)
})
afterEach(async () => {
  await act(async () => root.unmount())
  vi.restoreAllMocks()
  vi.resetAllMocks()
  vi.unstubAllGlobals()
})

async function renderPack(name = audit) {
  await act(async () => root.render(<MemoryRouter><AuditPackView audit={name}/></MemoryRouter>))
}
function rebuildButton() {
  return [...host.querySelectorAll("button")].find(button => button.textContent?.startsWith("Rebuild pack"))
}

it.each([null, "", "   "])("blocks rebuilding a missing pack with reason %j", async (input) => {
  auditPack.mockResolvedValue({ ...response, has_pack: false, pack: null })
  const prompt = vi.spyOn(window, "prompt").mockReturnValue(input)
  await renderPack()
  await act(async () => rebuildButton()!.click())
  expect(prompt).toHaveBeenCalledWith("Enter a reason note.")
  expect(rebuildAuditPack).not.toHaveBeenCalled()
  expect(rebuildButton()?.disabled).toBe(false)
})

it("submits a trimmed reason and displays the returned revision and archive link", async () => {
  auditPack.mockResolvedValue(response)
  rebuildAuditPack.mockResolvedValue({ ...response, pack: { ...response.pack, revision: 2,
    rebuild_reason: "Corrected totals", prior_revision_file: "/private/files/prior.json" } })
  vi.spyOn(window, "prompt").mockReturnValue("  Corrected totals  ")
  await renderPack()
  expect(rebuildButton()).toBeDefined()
  await act(async () => rebuildButton()!.click())
  expect(rebuildAuditPack).toHaveBeenCalledExactlyOnceWith(audit, "Corrected totals")
  const banner = host.querySelector("aside")
  expect(banner?.textContent).toContain("Revision 2")
  expect(banner?.textContent).toContain("Corrected totals")
  expect(banner?.querySelector("a")?.getAttribute("href")).toBe("/private/files/prior.json")
})

it("hides the saved-pack rebuild action when permission is denied", async () => {
  auditPack.mockResolvedValue({ ...response, can_rebuild: false })
  await renderPack()
  expect(rebuildButton()).toBeUndefined()
})

it.each(["resolve", "reject"])("keeps the active audit when a previous rebuild settles (%s)", async (outcome) => {
  const nextAudit = "NA-456"
  auditPack.mockResolvedValueOnce(response).mockResolvedValueOnce({ ...response, audit: nextAudit })
  const pending = Promise.withResolvers<typeof response>()
  rebuildAuditPack.mockReturnValue(pending.promise)
  vi.spyOn(window, "prompt").mockReturnValue("Corrected totals")

  await renderPack()
  await act(async () => rebuildButton()!.click())
  expect(rebuildAuditPack).toHaveBeenCalledOnce()
  await renderPack(nextAudit)
  expect(host.textContent).toContain(nextAudit)
  await act(async () => {
    if (outcome === "resolve") pending.resolve(response)
    else pending.reject(new Error("Rebuild failed for NA-123"))
  })
  expect(host.textContent).toContain(nextAudit)
  expect(host.querySelector('[role="alert"]')).toBeNull()
  expect(rebuildButton()?.disabled).toBe(false)
})

it("hides rebuild feedback in print on a legacy pack", async () => {
  auditPack.mockResolvedValue({ ...response, pack: { ...response.pack, version: 1 } })
  vi.spyOn(window, "prompt").mockReturnValue(" ")
  await renderPack()
  await act(async () => rebuildButton()!.click())
  const alert = host.querySelector('[role="alert"]')
  expect(alert?.textContent).toBe("Enter a reason note.")
  expect(alert?.classList.contains("print:hidden")).toBe(true)
})
