// @vitest-environment jsdom
import { act, Suspense } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import PackageElementsEditor from "../src/components/PackageElementsEditor"
import { mealPlansConfig } from "../src/screens/configs"
import { adoptUiLocale } from "../src/lib/money"

const { rpc } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn() }
})

vi.mock("../src/lib/api", async (original) => ({
  ...await original<typeof import("../src/lib/api")>(),
  call: (method: string, params: unknown) => rpc(method, params),
  getCurrentProperty: () => "Royal Kuwait",
}))

describe("PackageElementsEditor (P13)", () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(() => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    vi.stubGlobal("localStorage", jsdom.window.localStorage)
    host = document.createElement("div")
    document.body.appendChild(host)
    root = createRoot(host)
  })

  afterEach(async () => {
    await act(async () => root.unmount())
    host.remove()
    localStorage.clear()
    vi.unstubAllGlobals()
  })

  it("renders package elements, KWD 3dp live net room revenue preview, and saves Inclusive vs Separate Add-on mode", async () => {
    adoptUiLocale({ currency: "KWD", currency_symbol: "KD ", locale: "en-US" })
    rpc.mockReset().mockImplementation(async (method: string, params: Record<string, unknown>) => {
      if (method === "kamra.packages.list_package_elements") {
        return {
          holiday_package: "PKG-00001",
          package_name: "Royal Wellness 2N",
          package_nights: 2,
          currency: "KWD",
          folio_display_mode: "Inclusive",
          price_1_pax: 500,
          price_2_pax: 600,
          price_3_pax: 750,
          price_4_pax: 900,
          elements: [
            {
              name: "PE-1",
              element_name: "Breakfast",
              element_type: "Meal",
              transaction_code: "1100",
              charge_type: "Meal Plan",
              allowance_basis: "Per Adult Night",
              unit_allowance: 20,
              posting_rhythm: "Every Night",
              included_in_rate: 1,
              folio_display_mode: "Inclusive",
            },
            {
              name: "PE-2",
              element_name: "Spa Credit",
              element_type: "Spa",
              transaction_code: "3100",
              charge_type: "Spa",
              allowance_basis: "Per Room Night",
              unit_allowance: 20,
              posting_rhythm: "Every Night",
              included_in_rate: 1,
              folio_display_mode: "Inclusive",
            },
          ],
          transaction_codes: [
            { code: "1100", description: "Meal Plan", charge_type: "Meal Plan" },
            { code: "3100", description: "Spa", charge_type: "Spa" },
            { code: "3200", description: "Taxi", charge_type: "Taxi" },
          ],
        }
      }
      if (method === "kamra.packages.save_package_elements") {
        return { ok: true, folio_display_mode: params.folio_display_mode, elements: params.elements }
      }
      return {}
    })

    const reload = vi.fn()
    await act(async () => {
      root.render(
        <PackageElementsEditor
          row={{ name: "PKG-00001", package_name: "Royal Wellness 2N", package_nights: 2, price_2_pax: 600 }}
          reload={reload}
        />,
      )
    })

    await vi.waitFor(() => {
      expect(host.textContent).toContain("Package elements")
      expect(host.textContent).toContain("240.000")
    })

    const day = Array.from(host.querySelectorAll("label")).find(label => label.textContent?.includes("Consumption Day"))?.querySelector("select")
    expect(day?.value).toBe("Default")
    await act(async () => {
      day!.value = "Next Day"
      day!.dispatchEvent(new Event("change", { bubbles: true }))
    })

    // Switch folio display mode to Separate Add-on and save
    const sepBtn = Array.from(host.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Separate Add-on"),
    )
    expect(sepBtn).toBeDefined()
    await act(async () => sepBtn!.click())

    const saveBtn = Array.from(host.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Save elements"),
    )
    expect(saveBtn).toBeDefined()
    await act(async () => saveBtn!.click())

    expect(rpc).toHaveBeenCalledWith(
      "kamra.packages.save_package_elements",
      expect.objectContaining({
        holiday_package: "PKG-00001",
        elements: expect.arrayContaining([expect.objectContaining({ name: "PE-1", consumption_day: "Next Day" })]),
        folio_display_mode: "Separate Add-on",
      }),
    )
  })

  it("edits a meal plan through its configured drawer", async () => {
    const Editor = mealPlansConfig.extra!
    rpc.mockReset().mockResolvedValue({ elements: [], transaction_codes: [] })
    await act(async () => {
      root.render(<Suspense><Editor row={{ name: "CP" }} reload={vi.fn()} /></Suspense>)
    })
    expect(rpc).toHaveBeenCalledWith("kamra.packages.list_package_elements", { meal_plan: "CP" })
    expect(host.querySelector('[aria-label="Folio display"]')).toBeNull()
    expect(host.textContent).not.toContain("Net room revenue preview")
    const click = async (label: string) => {
      const button = Array.from(host.querySelectorAll("button")).find(b => b.textContent?.includes(label))!
      await act(async () => button.click())
    }
    await click("Add element")
    await click("Save elements")
    expect(rpc).toHaveBeenCalledWith("kamra.packages.save_package_elements", expect.objectContaining({
      meal_plan: "CP", elements: [expect.objectContaining({ consumption_day: "Default" })],
    }))
  })

  it("handles null/empty list_package_elements responses without throwing TypeError", async () => {
    const errSpy = vi.spyOn(console, "error").mockImplementation(() => {})
    rpc.mockReset().mockResolvedValue(null)
    try {
      await act(async () => {
        root.render(
          <PackageElementsEditor
            row={{ name: "PKG-00002", package_name: "Empty Pkg", package_nights: 1, price_2_pax: 100 }}
            reload={vi.fn()}
          />,
        )
      })
      await act(async () => {
        await Promise.resolve()
      })
      expect(host.textContent).toContain("Package elements")
      expect(host.querySelector(".text-rose-700")).toBeNull()
      expect(errSpy).not.toHaveBeenCalled()
    } finally {
      errSpy.mockRestore()
    }
  })
})
