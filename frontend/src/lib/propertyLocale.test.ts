// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest"

afterEach(() => {
  localStorage.clear()
  vi.unstubAllGlobals()
})

it.each(["", "Old Property"])("waits for confirmation with saved selection %j", async (saved) => {
  vi.resetModules()
  localStorage.setItem("kamra_property", saved)
  const request = vi.fn(async () => new Response(JSON.stringify({ message: { currency: "USD" } })))
  vi.stubGlobal("fetch", request)
  const { loadLocale } = await import("./money")
  const { setCurrentProperty } = await import("./api")
  await loadLocale()
  expect(request).not.toHaveBeenCalled()
  setCurrentProperty("Active Property")
  await loadLocale()
  expect(request).toHaveBeenCalledTimes(1)
  expect(request).toHaveBeenCalledWith("/api/method/kamra.api.property_locale",
    expect.objectContaining({ body: JSON.stringify({ property: "Active Property" }) }))
})
