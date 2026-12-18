// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { PrintOrientationControl } from "./PrintOrientationControl"

describe("PrintOrientationControl", () => {
  let host: HTMLDivElement

  beforeEach(() => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    localStorage.clear()
    host = document.createElement("div")
    document.body.appendChild(host)
  })

  afterEach(() => {
    host.remove()
    delete window.kamra_brand
    vi.unstubAllGlobals()
  })

  it("renders an accessible SAP Fiori segmented radiogroup with Auto, Landscape, Portrait and print:hidden", async () => {
    const root = createRoot(host)
    try {
      await act(async () => root.render(<PrintOrientationControl reportKey="audit-pack" width="wide" />))

      const wrapper = host.firstElementChild as HTMLElement
      expect(wrapper.className).toContain("print:hidden")

      const group = host.querySelector('[role="radiogroup"]') as HTMLElement
      expect(group).not.toBeNull()
      expect(group.getAttribute("aria-label") || host.textContent).toContain("Print orientation")

      const radios = [...group.querySelectorAll<HTMLButtonElement>('[role="radio"]')]
      expect(radios.map((r) => r.textContent?.trim())).toEqual(["Auto", "Landscape", "Portrait"])
      expect(radios.map((r) => r.getAttribute("aria-checked"))).toEqual(["true", "false", "false"])
    } finally {
      await act(async () => root.unmount())
    }
  })

  it("shows dynamic browser-picker vs orientation-override captions and persists per reportKey", async () => {
    window.kamra_brand = { product: "Kamra", assistant: "Eve", white_label: false }
    const root = createRoot(host)
    try {
      await act(async () => root.render(<PrintOrientationControl reportKey="reports" width="narrow" />))
      expect(host.textContent).toContain("Your browser's Layout option decides.")

      const radios = () => [...host.querySelectorAll<HTMLButtonElement>('[role="radio"]')]
      await act(async () => radios()[1].click()) // Landscape
      expect(radios().map((r) => r.getAttribute("aria-checked"))).toEqual(["false", "true", "false"])
      expect(localStorage.getItem("kamra.print.orientation.reports")).toBe("landscape")
      expect(host.textContent).toContain(
        "Kamra sets the page orientation. The browser's Layout option follows it.",
      )

      await act(async () => radios()[2].click()) // Portrait
      expect(radios().map((r) => r.getAttribute("aria-checked"))).toEqual(["false", "false", "true"])
      expect(localStorage.getItem("kamra.print.orientation.reports")).toBe("portrait")
      expect(host.textContent).toContain(
        "Kamra sets the page orientation. The browser's Layout option follows it.",
      )

      await act(async () => radios()[0].click()) // Auto on narrow -> back to browser decides
      expect(localStorage.getItem("kamra.print.orientation.reports")).toBe("auto")
      expect(host.textContent).toContain("Your browser's Layout option decides.")
    } finally {
      await act(async () => root.unmount())
    }
  })

  it("shows the orientation-override caption in Auto when width is wide", async () => {
    window.kamra_brand = { product: "Kamra", assistant: "Eve", white_label: false }
    const root = createRoot(host)
    try {
      await act(async () => root.render(<PrintOrientationControl reportKey="audit-pack" width="wide" />))
      expect(host.textContent).toContain(
        "Kamra sets the page orientation. The browser's Layout option follows it.",
      )
    } finally {
      await act(async () => root.unmount())
    }
  })

  it("moves roving focus and selection across ArrowRight, ArrowLeft, ArrowDown, ArrowUp, Home, and End", async () => {
    window.kamra_brand = { product: "Kamra", assistant: "Eve", white_label: false }
    const root = createRoot(host)
    const key = (target: Element, k: string) =>
      target.dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true, cancelable: true }))
    try {
      await act(async () => root.render(<PrintOrientationControl reportKey="kb-test" width="narrow" />))
      const radios = () => [...host.querySelectorAll<HTMLButtonElement>('[role="radio"]')]

      radios()[0].focus()
      expect(document.activeElement).toBe(radios()[0])

      // First ArrowRight: Auto -> Landscape, focus moves to Landscape
      await act(async () => { key(document.activeElement!, "ArrowRight") })
      expect(radios().map((r) => r.getAttribute("aria-checked"))).toEqual(["false", "true", "false"])
      expect(document.activeElement).toBe(radios()[1])

      // Second ArrowRight from focused Landscape -> Portrait
      await act(async () => { key(document.activeElement!, "ArrowRight") })
      expect(radios().map((r) => r.getAttribute("aria-checked"))).toEqual(["false", "false", "true"])
      expect(document.activeElement).toBe(radios()[2])

      // ArrowDown wraps Portrait -> Auto
      await act(async () => { key(document.activeElement!, "ArrowDown") })
      expect(radios().map((r) => r.getAttribute("aria-checked"))).toEqual(["true", "false", "false"])
      expect(document.activeElement).toBe(radios()[0])

      // ArrowUp wraps Auto -> Portrait
      await act(async () => { key(document.activeElement!, "ArrowUp") })
      expect(radios().map((r) => r.getAttribute("aria-checked"))).toEqual(["false", "false", "true"])
      expect(document.activeElement).toBe(radios()[2])

      // Home -> Auto
      await act(async () => { key(document.activeElement!, "Home") })
      expect(radios().map((r) => r.getAttribute("aria-checked"))).toEqual(["true", "false", "false"])
      expect(document.activeElement).toBe(radios()[0])

      // End -> Portrait
      await act(async () => { key(document.activeElement!, "End") })
      expect(radios().map((r) => r.getAttribute("aria-checked"))).toEqual(["false", "false", "true"])
      expect(document.activeElement).toBe(radios()[2])

      // ArrowLeft -> Landscape
      await act(async () => { key(document.activeElement!, "ArrowLeft") })
      expect(radios().map((r) => r.getAttribute("aria-checked"))).toEqual(["false", "true", "false"])
      expect(document.activeElement).toBe(radios()[1])
    } finally {
      await act(async () => root.unmount())
    }
  })

  it("uses defaultChoice='landscape' when no saved preference exists in localStorage", async () => {
    window.kamra_brand = { product: "Kamra", assistant: "Eve", white_label: false }
    const root = createRoot(host)
    try {
      await act(async () =>
        root.render(<PrintOrientationControl reportKey="audit-pack" width="wide" defaultChoice="landscape" />),
      )
      const radios = [...host.querySelectorAll<HTMLButtonElement>('[role="radio"]')]
      expect(radios.map((r) => r.getAttribute("aria-checked"))).toEqual(["false", "true", "false"])
    } finally {
      await act(async () => root.unmount())
    }
  })
})
