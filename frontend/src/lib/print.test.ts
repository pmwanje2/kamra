// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import {
  WIDE_COLUMN_THRESHOLD,
  effectiveOrientation,
  measureWidth,
  orientationCss,
  printWithOrientation,
  storeOrientation,
  storedOrientation,
} from "./print"

describe("lib/print orientation helper", () => {
  beforeEach(() => {
    localStorage.clear()
    document.head.querySelectorAll("style[data-print-orientation]").forEach((el) => el.remove())
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
    document.head.querySelectorAll("style[data-print-orientation]").forEach((el) => el.remove())
  })

  it("exports WIDE_COLUMN_THRESHOLD = 9", () => {
    expect(WIDE_COLUMN_THRESHOLD).toBe(9)
  })

  it("resolves effectiveOrientation across the full Auto/Landscape/Portrait x wide/narrow matrix", () => {
    expect(effectiveOrientation("auto", "wide")).toBe("landscape")
    expect(effectiveOrientation("auto", "narrow")).toBeNull()
    expect(effectiveOrientation("landscape", "wide")).toBe("landscape")
    expect(effectiveOrientation("landscape", "narrow")).toBe("landscape")
    expect(effectiveOrientation("portrait", "wide")).toBe("portrait")
    expect(effectiveOrientation("portrait", "narrow")).toBe("portrait")
  })

  it("emits exact orientationCss", () => {
    expect(orientationCss(null)).toBe("")
    expect(orientationCss("landscape")).toBe("@page { size: A4 landscape; }")
    expect(orientationCss("portrait")).toBe("@page { size: A4 portrait; }")
  })

  it("measures wide vs narrow tables using the first thead row against WIDE_COLUMN_THRESHOLD", () => {
    const host = document.createElement("div")
    expect(measureWidth(host)).toBe("narrow")

    const makeTable = (cols: number) =>
      `<table><thead><tr>${Array.from({ length: cols }, (_, i) => `<th>C${i + 1}</th>`).join("")}</tr></thead></table>`

    host.innerHTML = makeTable(8)
    expect(measureWidth(host)).toBe("narrow")

    host.innerHTML = makeTable(9)
    expect(measureWidth(host)).toBe("wide")

    host.innerHTML = makeTable(4) + makeTable(12)
    expect(measureWidth(host)).toBe("wide")
  })

  it("persists orientation independently per reportKey in localStorage", () => {
    expect(storedOrientation("audit-pack")).toBe("auto")
    storeOrientation("audit-pack", "portrait")
    storeOrientation("reports", "landscape")
    expect(localStorage.getItem("kamra.print.orientation.audit-pack")).toBe("portrait")
    expect(localStorage.getItem("kamra.print.orientation.reports")).toBe("landscape")
    expect(storedOrientation("audit-pack")).toBe("portrait")
    expect(storedOrientation("reports")).toBe("landscape")
    expect(storedOrientation("other")).toBe("auto")

    localStorage.setItem("kamra.print.orientation.corrupt", "diagonal")
    expect(storedOrientation("corrupt")).toBe("auto")
  })

  it("injects a single <style data-print-orientation>, calls window.print() after delayMs, and cleans up on afterprint", () => {
    const printSpy = vi.spyOn(window, "print").mockImplementation(() => {})
    printWithOrientation({ reportKey: "audit-pack", width: "wide" })

    const styles = document.head.querySelectorAll("style[data-print-orientation]")
    expect(styles).toHaveLength(1)
    expect(styles[0].textContent).toBe("@page { size: A4 landscape; }")
    expect(printSpy).not.toHaveBeenCalled()

    vi.advanceTimersByTime(60)
    expect(printSpy).toHaveBeenCalledOnce()

    window.dispatchEvent(new Event("afterprint"))
    expect(document.head.querySelectorAll("style[data-print-orientation]")).toHaveLength(0)
  })

  it("removes injected style via the 60s fallback timer when afterprint never fires and never duplicates styles", () => {
    vi.spyOn(window, "print").mockImplementation(() => {})
    printWithOrientation({ reportKey: "audit-pack", width: "wide", choice: "landscape" })
    printWithOrientation({ reportKey: "audit-pack", width: "wide", choice: "portrait" })

    const styles = document.head.querySelectorAll("style[data-print-orientation]")
    expect(styles).toHaveLength(1)
    expect(styles[0].textContent).toBe("@page { size: A4 portrait; }")

    vi.advanceTimersByTime(60_000)
    expect(document.head.querySelectorAll("style[data-print-orientation]")).toHaveLength(0)
  })

  it("injects no style when effective orientation is null (auto + narrow) and supports delayMs: 0 synchronous print", () => {
    const printSpy = vi.spyOn(window, "print").mockImplementation(() => {})
    printWithOrientation({ reportKey: "folio", width: "narrow", delayMs: 0 })

    expect(document.head.querySelectorAll("style[data-print-orientation]")).toHaveLength(0)
    expect(printSpy).toHaveBeenCalledOnce()
  })

  it("supports an explicit defaultChoice when localStorage has no saved override", () => {
    expect(storedOrientation("audit-pack", "landscape")).toBe("landscape")
    storeOrientation("audit-pack", "portrait")
    expect(storedOrientation("audit-pack", "landscape")).toBe("portrait")
  })
})
