// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest"

afterEach(() => {
  delete window.kamra_brand
  localStorage.clear()
  vi.unstubAllGlobals()
})

it.each(["", "Old Property"])("waits for confirmation with saved selection %j", async (saved) => {
  vi.resetModules()
  window.kamra_brand = { product: "", assistant: "", white_label: true }
  localStorage.setItem("kamra_property", saved)
  const request = vi.fn(async () => new Response(JSON.stringify({ message: { currency: "USD" } })))
  vi.stubGlobal("fetch", request)
  const { loadLocale } = await import("./money")
  const { setCurrentProperty } = await import("./api")
  await loadLocale()
  expect(request).not.toHaveBeenCalled()
  setCurrentProperty("Route Property")
  await loadLocale()
  expect(request).not.toHaveBeenCalled()
  setCurrentProperty("Active Property", { confirmed: true })
  await loadLocale()
  expect(request).toHaveBeenCalledTimes(1)
  expect(request).toHaveBeenCalledWith("/api/method/kamra.api.property_locale",
    expect.objectContaining({ body: JSON.stringify({ property: "Active Property" }) }))
})
