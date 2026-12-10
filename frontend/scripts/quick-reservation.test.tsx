import { expect, test } from "vitest"
import { withDesk } from "./tariff-test-fixture.mjs"
import type { Page, Route } from "playwright"

const currencies = ["Available", "Missing", "Stale", "Unapproved", "Available"].map((status, i) => ({
  currency: ["USD", "EUR", "KES", "CAD", "UGX"][i],
  status,
}))
const options = {
  room_types: [{ name: "STD", room_type_name: "Standard" }],
  rate_plans: [{ name: "CORP", rate_plan_name: "Corporate" }],
  default_plan: "CORP",
  meal_plans: [],
  companies: [],
  travel_agents: [],
  experiences: [],
  ota_channels: [],
  salutations: ["Dr"],
  price_currencies: currencies,
  rates_include_tax: true,
  desk_rate_raise_limit_pct: 10,
  fixed_rate_reason_codes: [
    { name: "RATE-MGR", code: "RATE-MGR", description: "Manager agreement", requires_supervisor: 1 },
    { name: "PROMO", code: "PROMO", description: "Promotion", requires_supervisor: 1 },
  ],
  can_discount: true,
  can_set_rate: false,
  assign_room_on_booking: true,
  property: {
    local_datetime: "2030-03-05 02:00:00",
    business_date: "2030-03-04",
    country: "Uganda",
    checkin_time: "14:00",
    checkout_time: "11:00",
  },
}
const propertyLocale = {
  locale: "en-UG",
  currency: "UGX",
  currency_symbol: "Sh",
  payment_modes: ["Cash"],
  fx_currencies: ["USD"],
}
const responses = {
  "kamra.api.booking_options": options,
  "kamra.api.tape_chart": {
    start: "2030-03-04",
    dates: ["2030-03-04"],
    conflicts: [],
    position: [
      {
        date: "2030-03-04",
        sold: 0,
        capacity: 1,
        occupancy: 0,
        limit: 1,
        overbooked: false,
        premium_pct: 0,
        min_rate: 0,
      },
    ],
    rooms: [
      {
        name: "ROOM-101",
        room_number: "101",
        room_type: "STD",
        room_type_name: "Standard",
        floor: "1",
        housekeeping_status: "Clean",
        bookings: [],
        blocks: [],
      },
    ],
  },
  "kamra.api.guest_search": [
    {
      name: "G1",
      full_name: "Jane Doe",
      salutation: "Dr",
      phone: "+256772111222",
      email: "jane@example.invalid",
      vip: 1,
    },
  ],
  "kamra.api.get_quote": (a: Record<string, unknown>) => ({
    amount_after_tax: 400,
    nightly: [{ date: a.check_in_date, rate: 400 }],
    room_total: 400,
    nights: 1,
    totals: { total: 400 },
    line_items: [],
    tax_amount: 0,
    meal_total: 0,
    discount: 0,
    fixed_rate: a.fixed_rate_amount
      ? {
          basis: a.fixed_rate_basis,
          currency: a.fixed_rate_currency,
          amount: a.fixed_rate_amount,
          fx_rate: 4000,
          fx_date: "2030-03-04",
          home_currency: "UGX",
          cut_pct: a.fixed_rate_amount === 999 ? 0 : 33.333333333333336,
          raise_pct: a.fixed_rate_amount === 999 ? 33.333333333333336 : 0,
          nightly: [
            {
              date: a.check_in_date,
              entry: a.fixed_rate_amount === 999 ? 200000 : 100000,
              published: 150000,
            },
          ],
          total_quote_currency: 172.84,
          total_home: 703001,
          approval_waived_by_policy: a.fixed_rate_amount !== 25,
          raise_allowed: a.fixed_rate_amount !== 999,
          needs_supervisor: a.fixed_rate_amount === 25,
          supervisors: [{ user: "GM", full_name: "Manager" }],
        }
      : undefined,
  }),
}
async function open(page: Page, initial: object) {
  await page.evaluate(
    (detail) => window.dispatchEvent(new CustomEvent("kamra:open-booking", { detail })),
    initial,
  )
}
test("quotes the selected plan, renders server totals and governance, then hands the titled guest to Look-to-Book", async () => {
  await withDesk(async (page: Page, requests: { method: string; args: Record<string, unknown> }[]) => {
    await page.setViewportSize({ width: 1280, height: 720 })
    page.setDefaultTimeout(15000)
    await page.goto("/tape")
    await page
      .locator('[data-room="ROOM-101"]')
      .getByRole("button", { name: "New booking", exact: true })
      .first()
      .click()
    const d = page.getByRole("dialog")
    expect(await d.getByLabel("Check-in date", { exact: true }).inputValue()).toBe("2030-03-04")
    expect(await d.getByLabel("Room", { exact: true }).inputValue()).toBe("ROOM-101")
    expect(await d.evaluate((el) => el.scrollHeight <= el.clientHeight + 1)).toBe(true)
    const currency = d.getByLabel("Currency", { exact: true })
    for (const c of currencies) {
      const o = currency.locator('option[value="' + c.currency + '"]')
      expect(await o.evaluate((el) => (el as HTMLOptionElement).disabled), c.currency).toBe(
        c.status !== "Available",
      )
      expect(await o.getAttribute("title")).toBe(c.status)
    }
    await currency.selectOption("USD")
    await d.getByRole("button", { name: "Edit nightly rate" }).click()
    await d.getByLabel("Nightly rate").fill("25")
    await d.getByLabel("Tax basis").selectOption("net")
    await d.getByLabel("Manager PIN").waitFor()
    await d.getByText("−33.3%", { exact: true }).waitFor()
    await d.getByText("Locked rate: 1 USD = 4,000 UGX · 4 Mar 2030", { exact: true }).waitFor()
    await d.getByLabel("Manager", { exact: true }).selectOption("GM")
    await d.getByLabel("Manager PIN").fill("1234")
    expect(await d.locator("output").innerText()).toContain("USD 172.84 · UGX 703,001")
    expect(
      requests.some(
        (r) =>
          r.method === "kamra.api.get_quote" &&
          r.args.fixed_rate_basis === "net" &&
          r.args.rate_plan === "CORP",
      ),
    ).toBe(true)
    await d.getByLabel("Nightly rate").fill("999")
    await d.getByText("Rate exceeds the desk limit.").waitFor()
    await d.getByText("+33.3%", { exact: true }).waitFor()
    expect(await d.getByRole("button", { name: "Confirm booking" }).isDisabled()).toBe(true)
    await d.getByLabel("Guest name").fill("Jane")
    await d.getByRole("button", { name: /Jane Doe/ }).click()
    expect(await d.getByLabel("Salutation").inputValue()).toBe("Dr")
    expect(await d.getByLabel("Email", { exact: true }).count()).toBe(0)
    await d.getByText("VIP", { exact: true }).waitFor()
    const handoff = page.evaluate(
      () =>
        new Promise((resolve) =>
          window.addEventListener("kamra:open-booking", (e) => resolve((e as CustomEvent).detail), {
            once: true,
          }),
        ),
    )
    await d.getByRole("button", { name: /Open full booking form/ }).click()
    expect(await handoff).toMatchObject({
      mode: "full",
      salutation: "Dr",
      phone: "+256772111222",
      fixed_rate: { amount: 999, currency: "USD", basis: "net" },
    })
    await d.getByLabel("Booking mode").waitFor({ timeout: 15000 })
    await d.getByText("Active fixed rate", { exact: true }).waitFor()
    await d.getByRole("button", { name: "Edit nightly rate" }).click()
    expect(await d.getByLabel("Nightly rate").inputValue()).toBe("999")
    await d.getByRole("button", { name: "Use published rate" }).click()
  }, responses)
}, 60000)

test("mobile room rows stack, multi-room hides discounts and the viewer can default to full booking", async () => {
  await withDesk(async (page: Page) => {
    await page.setViewportSize({ width: 375, height: 720 })
    page.setDefaultTimeout(15000)
    await page.goto("/rooms")
    const trigger = page.getByRole("button", { name: "New booking", exact: true })
    await trigger.click({ timeout: 15000 })
    const d = page.getByRole("dialog")
    await d.getByRole("button", { name: "+ Add room", exact: true }).click()
    await d.getByRole("button", { name: /More details/ }).click()
    expect(await d.getByLabel("Discount (%)").count()).toBe(0)
    expect(
      await d.evaluate(
        (el) =>
          el.scrollWidth <= el.clientWidth &&
          getComputedStyle(el.querySelector(".quick-grid")!).gridTemplateColumns.split(" ").length === 1,
      ),
    ).toBe(true)
    await d.getByLabel("Always open the full form").check()
    await d.getByRole("button", { name: "Cancel", exact: true }).click()
    await trigger.click({ timeout: 15000 })
    await d.getByLabel("Booking mode").waitFor({ timeout: 15000 })
    expect(await d.getByLabel("Always open the full form").count()).toBe(0)
  }, responses)
}, 60000)

test.each([true, false])(
  "walk-in payment follows the cashier PIN requirement (%s)",
  async (required) => {
    await withDesk(
      async (page: Page, requests: { method: string; args: Record<string, unknown> }[]) => {
        page.setDefaultTimeout(15000)
        await page.goto("/rooms")
        await page.getByRole("button", { name: "New booking", exact: true }).waitFor()
        await open(page, { walkIn: true, guest_name: "Walk Guest", room_type: "STD", room: "ROOM-101" })
        const d = page.getByRole("dialog", { name: "New booking" })
        await d.getByRole("button", { name: /More details/ }).click()
        expect(await d.getByLabel("Check-in date", { exact: true }).inputValue()).toBe("2030-03-04")
        expect(await d.getByLabel("Check-in date", { exact: true }).isDisabled()).toBe(true)
        if (!required)
          await d.getByRole("group", { name: "Tender currency" }).getByRole("button", { name: "USD" }).click()
        await d.getByLabel("Payment amount").fill("100")
        if (!required) {
          const equivalent = d.getByText("Local equivalent", { exact: true }).locator("..").locator("dd")
          await expect.poll(() => equivalent.textContent()).toBe("UGX 399,900")

          // Keep the new stay quote in flight after the FX quote has arrived.
          const pending = Promise.withResolvers<Route>()
          await page.route("**/api/method/kamra.api.get_quote", route => pending.resolve(route), { times: 1 })
          await d.getByLabel("Adults", { exact: true }).fill("3")
          const route = await pending.promise
          try {
            expect(await d.getByText("Change due", { exact: true }).count()).toBe(0)
            expect(await d.getByText("Credit on folio", { exact: true }).count()).toBe(0)
          } finally {
            await route.fulfill({ json: { message: { amount_after_tax: 400000 } } })
          }
          await d.getByText("Remaining balance", { exact: true }).waitFor()
        }
        await d.getByRole("button", { name: "Walk-in", exact: true }).click()
        if (required) {
          await page.getByRole("heading", { name: "Cashier PIN" }).waitFor()
          expect(requests.some((r) => r.method === "kamra.api.walk_in")).toBe(false)
        } else {
          await d.waitFor({ state: "detached" })
          expect(requests.find((r) => r.method === "kamra.api.walk_in")?.args).toMatchObject({
            payment_amount: 100,
            currency: "USD",
            quote_id: "FX1",
            room: "ROOM-101",
          })
        }
      },
      {
        ...responses,
        "kamra.api.property_locale": propertyLocale,
        "kamra.ledger.list_exchange_rates": {
          business_date: "2030-03-04",
          settlement_rates: [{
            currency: "USD",
            rate: 3999,
            settlement_rate: 3999,
            rate_type: "M",
            rate_source: "Currency Exchange",
            rate_date: "2030-03-04",
            valid_through: "2030-03-04",
            tenderable: true,
          }],
        },
        "kamra.ledger.payment_rate": {
          currency: "USD",
          home_currency: "UGX",
          rate: 3999,
          rate_date: "2030-03-04",
          home_amount: 399900,
          quote_id: "FX1",
        },
        "kamra.api.cashier_pin_status": { required, has_pin: true, unlocked: false },
        "kamra.api.walk_in": { reservation: "RES" },
      },
    )
  },
  60000,
)

test("books a group with each room's approved fixed rate and desk reason", async () => {
  await withDesk(
    async (page: Page, requests: { method: string; args: { rooms?: { fixed_rate_amount: number }[] } }[]) => {
      page.setDefaultTimeout(15000)
      await page.goto("/rooms")
      await page.getByRole("button", { name: "New booking", exact: true }).waitFor()
      await open(page, { room_type: "STD", guest_name: "Group lead" })
      const d = page.getByRole("dialog", { name: "New booking" })
      await d.getByRole("button", { name: "+ Add room", exact: true }).click()
      for (const [i, amount] of [25, 120].entries()) {
        await d.getByRole("button", { name: "Edit nightly rate" }).first().click()
        await d.getByLabel("Nightly rate").nth(i).fill(String(amount))
        await d.getByLabel("Reason code").nth(i).selectOption("PROMO")
        await d.getByLabel("Note", { exact: true }).nth(i).fill("Corporate agreement")
        if (i === 0) {
          await d.getByLabel("Manager", { exact: true }).selectOption("GM")
          await d.getByLabel("Manager PIN").fill("1234")
        }
      }
      await d.locator("output").filter({ hasText: "UGX 1,406,002" }).waitFor()
      await d.getByRole("button", { name: "Confirm booking" }).click()
      await d.waitFor({ state: "detached" })
      expect(requests.find((r) => r.method === "kamra.api.create_group_booking")?.args).toMatchObject({
        status: "Confirmed",
        fixed_rate_reason_code: "PROMO",
        fixed_rate_note: "Corporate agreement",
        rooms: [25, 120].map((amount) => ({
          ...(amount === 25 ? { supervisor_user: "GM", supervisor_pin: "1234" } : {}),
          fixed_rate_amount: amount,
          fixed_rate_basis: "gross",
          rate_plan: "CORP",
          fixed_rate_reason_code: "PROMO",
          fixed_rate_note: "Corporate agreement",
        })),
      })
      expect(
        requests
          .find((r) => r.method === "kamra.api.create_group_booking")
          ?.args.rooms?.map((r) => r.fixed_rate_amount),
      ).toEqual([25, 120])
    },
    {
      ...responses,
      "kamra.api.create_group_booking": { group_booking: "G1", created: ["A", "B"], skipped: [] },
    },
  )
}, 60000)

test("surfaces quote policy, empty supervisor lists and closed rates", async () => {
  await withDesk(
    async (page: Page) => {
      page.setDefaultTimeout(15000)
      await page.goto("/rooms")
      await page.getByRole("button", { name: "New booking", exact: true }).click()
      const d = page.getByRole("dialog")
      await d.getByText("Approval waived by property policy").waitFor()
      await d
        .getByText(
          "KMR-PIN-001: No manager at this property has an approval PIN yet. A manager enrols one under My Approval PIN.",
        )
        .waitFor()
      await d.getByText("Closed to arrival", { exact: true }).first().waitFor()
      expect(await d.getByRole("button", { name: "Confirm booking" }).isDisabled()).toBe(true)
    },
    {
      ...responses,
      "kamra.api.get_quote": {
        amount_after_tax: 400,
        comp_governance: { needs_supervisor: true, supervisors: [] },
        discount_governance: { approval_waived_by_policy: true },
        restriction: {
          allowed: false,
          summary: "Closed to arrival",
          violations: [{ code: "CTA", message: "Closed to arrival" }],
        },
      },
    },
  )
}, 60000)

test.each([
  { mode: "quick", canSetRate: false }, { mode: "full", canSetRate: false },
  { mode: "quick", canSetRate: true }, { mode: "full", canSetRate: true },
])("within-limit RATE-MGR approval in $mode with can_set_rate=$canSetRate", async ({ mode, canSetRate }) => {
  await withDesk(async (page: Page, requests: { method: string; args: Record<string, unknown> }[]) => {
    page.setDefaultTimeout(15000)
    await page.goto("/rooms")
    await page.getByRole("button", { name: "New booking", exact: true }).waitFor()
    const fixed = { amount: 90, currency: "USD", basis: "gross", reason_code: "RATE-MGR", note: "Matched contract" }
    await open(page, {
      mode, room_type: "STD", rate_plan: "CORP", guest_name: "Rate Guest", date: "2030-03-05",
      ...(mode === "full" ? { fixed_rate: fixed } : {}),
    })
    const dialog = page.getByRole("dialog")
    if (mode === "quick") {
      await dialog.getByLabel("Currency", { exact: true }).selectOption("USD")
      await dialog.getByRole("button", { name: "Edit nightly rate" }).click()
      await dialog.getByLabel("Nightly rate").fill("90")
      await dialog.getByLabel("Reason code").selectOption("RATE-MGR")
      await dialog.getByLabel("Note", { exact: true }).fill(fixed.note)
    } else {
      await dialog.getByText("Active fixed rate", { exact: true }).waitFor()
    }

    const confirm = dialog.getByRole("button", { name: "Confirm booking", exact: true })
    const quotes = () => requests.filter(r => r.method === "kamra.api.get_quote")
    await expect.poll(() => quotes().some(r => r.args.fixed_rate_reason_code === "RATE-MGR"), {timeout: 15000}).toBe(true)
    expect(quotes().every(r => !("fixed_rate_note" in r.args))).toBe(true)
    if (canSetRate) {
      await expect.poll(() => confirm.isEnabled()).toBe(true)
      if (mode === "full") await dialog.getByRole("button", { name: "Edit nightly rate" }).click()
      expect(await dialog.getByLabel("Manager PIN").count()).toBe(0)
      expect(
        await dialog
          .getByText(
            "KMR-PIN-001: No manager at this property has an approval PIN yet. A manager enrols one under My Approval PIN.",
          )
          .count(),
      ).toBe(0)
      return
    }
    await dialog.getByLabel("Manager PIN").waitFor()
    expect(await confirm.isDisabled()).toBe(true)
    await dialog.getByLabel("Manager", { exact: true }).selectOption("GM")
    expect(await confirm.isDisabled()).toBe(true)
    await dialog.getByLabel("Manager PIN").fill("1234")
    await expect.poll(() => confirm.isEnabled()).toBe(true)
  }, {
    ...responses,
    "kamra.api.booking_options": { ...options, can_set_rate: canSetRate },
    "kamra.api.whoami": { user: "desk@example.invalid", full_name: "Desk user", roles: [canSetRate ? "Hotel Admin" : "Front Desk"] },
    "kamra.api.get_quote": (args: Record<string, unknown>) => {
      const quote = responses["kamra.api.get_quote"](args)
      return { ...quote, fixed_rate: quote.fixed_rate && {
        ...quote.fixed_rate, cut_pct: 10, needs_supervisor: false, approval_waived_by_policy: false,
        supervisors: canSetRate ? [] : quote.fixed_rate.supervisors,
        nightly: [{ date: args.check_in_date, entry: 360000, published: 400000 }],
      } }
    },
  })
}, 60000)

test.each([true, false])("front desk restriction override with policy waiver=%s", async (waived) => {
  const violations = [{
    code: "cta", date: "2030-03-05", scope: "property", message: "Closed to arrival on 2030-03-05.",
  }]
  const managers = waived ? [] : [{ user: "GM", full_name: "Manager" }]
  const reason = "Existing corporate commitment"
  await withDesk(async (page: Page, requests: { method: string; args: Record<string, unknown> }[]) => {
    page.setDefaultTimeout(15000)
    await page.goto("/rooms")
    await page.getByRole("button", { name: "New booking", exact: true }).waitFor()
    await open(page, { guest_name: "Corporate guest", room_type: "STD", date: "2030-03-05" })
    const dialog = page.getByRole("dialog")
    const confirm = dialog.getByRole("button", { name: "Confirm booking", exact: true })
    const approve = dialog.getByRole("button", { name: "Approve restriction override" })
    await dialog.getByLabel("Restriction override reason").fill(reason)
    expect(await confirm.isDisabled()).toBe(true)
    if (waived) {
      await dialog.getByText("Approval waived by property policy").waitFor()
      expect(await dialog.getByLabel("Manager PIN").count()).toBe(0)
    } else {
      expect(await approve.isDisabled()).toBe(true)
      await dialog.getByLabel("Manager", { exact: true }).selectOption("GM")
      expect(await approve.isDisabled()).toBe(true)
      await dialog.getByLabel("Manager PIN").fill("1234")
    }
    await approve.click()
    await confirm.click()
    await dialog.waitFor({ state: "detached" })
    const args = requests.find(r => r.method === "kamra.api.create_booking")?.args
    expect(args).toMatchObject({ restriction_override_reason: reason, restriction_override_violations: violations })
    if (waived) {
      expect(args).not.toHaveProperty("restriction_supervisor_user")
      expect(args).not.toHaveProperty("restriction_supervisor_pin")
    } else {
      expect(args).toMatchObject({ restriction_supervisor_user: "GM", restriction_supervisor_pin: "1234" })
    }
  }, {
    ...responses,
    "kamra.api.whoami": { user: "desk@example.invalid", full_name: "Desk user", roles: ["Front Desk"] },
    "kamra.api.get_quote": {
      amount_after_tax: 400, restriction: {
        allowed: false, violations, summary: violations[0].message,
        can_override_restrictions: waived, restriction_supervisors: managers,
        needs_supervisor: !waived, supervisors: managers, approval_waived_by_policy: waived,
        policy_state: waived ? "pin_bypassed_by_property_policy" : null,
      },
    },
    "kamra.api.create_booking": { reservation: "RES-CTA" },
  })
}, 60000)
