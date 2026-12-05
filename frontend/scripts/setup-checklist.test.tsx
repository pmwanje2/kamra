// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Outlet, Route, Routes } from "react-router-dom"
import { expect, it, vi } from "vitest"
import FinishSetup from "../src/screens/FinishSetup"
import SetupNag from "../src/components/SetupNag"

const { rpc, viewProperty } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn(), viewProperty: { value: "" } }
})
vi.mock("../src/lib/api", async (original) => ({
  ...await original<typeof import("../src/lib/api")>(), call: rpc, getCurrentProperty: () => viewProperty.value,
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ status: "authed", roles: ["Hotel Admin"] }) }))

it.each(["banner", "screen"])("waits for the selected property before loading the %s", async (view) => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  viewProperty.value = view === "banner" ? "Cached hotel" : ""
  rpc.mockReset().mockResolvedValue({ items: [], done: 0, total: 0, percent: 100 })
  const root = createRoot(document.createElement("div"))
  const render = (property: string) => act(async () => root.render(
    <MemoryRouter><Routes><Route element={<Outlet context={{ property }} />}>
      <Route index element={view === "banner" ? <SetupNag property={property} /> : <FinishSetup />} />
    </Route></Routes></MemoryRouter>,
  ))
  try {
    await render("")
    expect(rpc).not.toHaveBeenCalled()
    await render("Selected hotel")
    expect(rpc).toHaveBeenCalledExactlyOnceWith("kamra.onboarding.setup_checklist", { property: "Selected hotel" })
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})
