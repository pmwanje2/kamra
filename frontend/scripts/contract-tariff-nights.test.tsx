// @vitest-environment jsdom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { TariffNight, TariffRoomTotal } from "../src/components/ContractTariff"

vi.hoisted(() => {
  // Node's own localStorage stub hides jsdom's; the money module reads it on import.
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
})

// Round 6 (P0-1, OPERA Rate Changes During Stay): a contract stay over a tariff renewal shows each
// night's own rate and adds its nights up, rather than multiplying the check-in night.
const nights = [
  { date: "2026-12-30", nightly: 100, agreed_rate: 365000, item_price: "IP-2026" },
  { date: "2026-12-31", nightly: 100, agreed_rate: 365000, item_price: "IP-2026" },
  { date: "2027-01-01", nightly: 200, agreed_rate: 730000, item_price: "IP-2027" },
]
const tariff = { currency: "USD", nightly: 100, property_currency: "UGX", fx_rate: 3650, fx_date: "2026-12-20" }

describe("Contract tariff nights", () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(() => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    host = document.createElement("div")
    document.body.append(host)
    root = createRoot(host)
  })

  afterEach(async () => {
    await act(async () => root.unmount())
    host.remove()
    vi.unstubAllGlobals()
  })

  it("adds up each night's own tariff for the room subtotal", async () => {
    await act(async () => root.render(<TariffRoomTotal tariff={{ ...tariff, nights }} nights={3} agreedRate={365000}
      locale="en" />))
    expect(host.textContent).toBe("Room tariff subtotal: USD 400.00 · UGX 1,460,000")
  })

  it("keeps the one-rate subtotal for a contract without nights", async () => {
    await act(async () => root.render(<TariffRoomTotal tariff={tariff} nights={3} agreedRate={365000} locale="en" />))
    expect(host.textContent).toBe("Room tariff subtotal: USD 300.00 · UGX 1,095,000")
  })

  it("lists the nights whose tariff differs from the check-in night", async () => {
    await act(async () => root.render(<TariffNight tariff={{ ...tariff, nights }} agreed_rate={365000} />))
    expect(host.textContent).toContain("USD 100.00 / night · UGX 365,000 at 3,650 (Dec 20, 2026)")
    expect(host.textContent).toContain("Jan 1, 2027: USD 200.00 · UGX 730,000")
    expect(host.textContent).not.toContain("Dec 31, 2026:")
  })

  // Round 8 (P2-R7-2): a stay shortened from the front, or moved to other dates, keeps its check-in
  // night's scalars for the override check; the headline is the stay's own first night.
  it("heads a stay that no longer has its check-in night with its first remaining night", async () => {
    for (const remaining of [[nights[2]], [{ ...nights[2], date: "2027-01-05" }, { ...nights[2], date: "2027-01-06" }]]) {
      await act(async () => root.render(<TariffNight tariff={{ ...tariff, nights: remaining }} agreed_rate={365000} />))
      expect(host.textContent).toBe("USD 200.00 / night · UGX 730,000 at 3,650 (Dec 20, 2026)")
    }
  })

  it("lists the nights whose tariff differs from the stay's first night", async () => {
    const shortened = [nights[1], nights[2]]
    await act(async () => root.render(<TariffNight tariff={{ ...tariff, nights: shortened }} agreed_rate={365000} />))
    expect(host.textContent).toContain("USD 100.00 / night · UGX 365,000 at 3,650 (Dec 20, 2026)")
    expect(host.textContent).toContain("Jan 1, 2027: USD 200.00 · UGX 730,000")
    const moved = [nights[2], { ...nights[0], date: "2027-01-02" }]
    await act(async () => root.render(<TariffNight tariff={{ ...tariff, nights: moved }} agreed_rate={365000} />))
    expect(host.textContent).toContain("USD 200.00 / night · UGX 730,000 at 3,650 (Dec 20, 2026)")
    expect(host.textContent).toContain("Jan 2, 2027: USD 100.00 · UGX 365,000")
    expect(host.textContent).not.toContain("Jan 1, 2027:")
  })

  it("P3-02: omits duplicate home amount and 'at 1 (date)' FX suffix when contract currency equals property currency", async () => {
    const homeTariff = {
      currency: "UGX",
      nightly: 250000,
      property_currency: "UGX",
      fx_rate: 1,
      fx_date: "2026-12-10",
    }
    await act(async () => root.render(<TariffNight tariff={homeTariff} agreed_rate={250000} />))
    expect(host.textContent).toBe("UGX 250,000 / night")
    expect(host.textContent).not.toContain("at 1")
    expect(host.textContent).not.toContain("Dec 10, 2026")

    const homeNights = [
      { date: "2026-12-30", nightly: 250000, agreed_rate: 250000, item_price: "IP-1" },
      { date: "2027-01-01", nightly: 300000, agreed_rate: 300000, item_price: "IP-2" },
    ]
    await act(async () => root.render(<TariffNight tariff={{ ...homeTariff, nights: homeNights }} agreed_rate={250000} />))
    expect(host.textContent).toContain("UGX 250,000 / night")
    expect(host.textContent).toContain("Jan 1, 2027: UGX 300,000")
    expect(host.textContent).not.toContain("UGX 300,000 · UGX 300,000")
    expect(host.textContent).not.toContain("at 1")
  })

  it("P2-5: shows the billed home agreed_rate when same-currency nightly differs due to rounding or discount (summary and per-night lines, without 'at 1')", async () => {
    const roundedTariff = {
      currency: "UGX",
      nightly: 251234,
      property_currency: "UGX",
      fx_rate: 1,
      fx_date: "2026-12-10",
    }
    await act(async () => root.render(<TariffNight tariff={roundedTariff} agreed_rate={251000} />))
    expect(host.textContent).toBe("UGX 251,234 / night · UGX 251,000")
    expect(host.textContent).not.toContain("at 1")
    expect(host.textContent).not.toContain("Dec 10, 2026")

    const roundedNights = [
      { date: "2026-12-30", nightly: 251234, agreed_rate: 251000, item_price: "IP-1" },
      { date: "2027-01-01", nightly: 301400, agreed_rate: 301000, item_price: "IP-2" },
    ]
    await act(async () =>
      root.render(<TariffNight tariff={{ ...roundedTariff, nights: roundedNights }} agreed_rate={251000} />),
    )
    expect(host.textContent).toContain("UGX 251,234 / night · UGX 251,000")
    expect(host.textContent).toContain("Jan 1, 2027: UGX 301,400 · UGX 301,000")
    expect(host.textContent).not.toContain("at 1")

    // Discounted per-night same-currency rate also displays the billed agreed amount
    await act(async () =>
      root.render(
        <TariffNight
          tariff={{ ...roundedTariff, nightly: 250000 }}
          agreed_rate={225000}
        />,
      ),
    )
    expect(host.textContent).toBe("UGX 250,000 / night · UGX 225,000")
    expect(host.textContent).not.toContain("at 1")
  })
})
