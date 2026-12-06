// @vitest-environment jsdom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import Login from "../src/screens/Login"
import { getSiteInfo } from "../src/lib/siteInfo"
import { call, callGuest, login, requestPasswordReset } from "../src/lib/api"

vi.mock("../src/lib/siteInfo", () => ({ getSiteInfo: vi.fn(), versionLabel: () => null }))
vi.mock("../src/lib/api", () => ({ call: vi.fn(), callGuest: vi.fn(), login: vi.fn(), requestPasswordReset: vi.fn() }))

let host: HTMLDivElement
let root: Root
const success = vi.fn()
const divider = "Or sign in with email and password"

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  vi.stubGlobal("localStorage", jsdom.window.localStorage)
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
})
afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

async function render(names?: string[]) {
  const social_logins = names?.map(name => ({ name, provider_name: "Hotel " + name }))
  vi.mocked(getSiteInfo).mockResolvedValue({ central_login: false, demo_mode: false, social_logins })
  await act(async () => root.render(<Login onSuccess={success} />))
}

function button(label: string) {
  return Array.from(host.querySelectorAll("button")).find(el => el.textContent === label)
}

function captureNavigation() {
  const assign = vi.fn()
  vi.stubGlobal("window", Object.create(window, { location: { value: { assign } } }))
  return assign
}

it.each(["/oauth/start", "https://id.example/start", "http://localhost:3000/start", "http://127.0.0.1/start"])(
  "requests fresh state only when the selected provider is clicked, without URL.canParse (%s)", async url => {
    class LegacyURL extends URL {}
    Object.defineProperty(LegacyURL, "canParse", { value: undefined })
    vi.stubGlobal("URL", LegacyURL)
    await render(["one", "two"])
    expect(callGuest).not.toHaveBeenCalled()
    expect(host.textContent).toContain(divider)
    const assign = captureNavigation()
    vi.mocked(callGuest).mockResolvedValue({ auth_url: url })
    await act(async () => button("Sign in with Hotel two")!.click())
    expect(callGuest).toHaveBeenCalledExactlyOnceWith("kamra.public_api.start_social_login", { provider: "two" })
    expect(assign).toHaveBeenCalledExactlyOnceWith(url)
    expect(login).not.toHaveBeenCalled()
  },
)

it.each(["javascript:alert(1)", "//outside.example", "/\\outside.example", "http://id.example", "http://localhost.evil", null])(
  "keeps local sign-in available after invalid start response (%s)", async auth_url => {
    await render(["one"])
    const assign = captureNavigation()
    vi.mocked(callGuest).mockResolvedValue({ auth_url })
    expect(button("Sign in with Hotel one")).toBeDefined()
    await act(async () => button("Sign in with Hotel one")!.click())
    expect(assign).not.toHaveBeenCalled()
    expect(host.textContent).toContain("Sign-in failed")
    expect(button("Forgot password?")).toBeUndefined()
    expect(button("Sign in with Hotel one")?.disabled).toBe(false)
  },
)

async function fill(selector: string, value: string) {
  const input = host.querySelector<HTMLInputElement>(selector)!
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value)
    input.dispatchEvent(new Event("input", { bubbles: true }))
  })
}

it("keeps local login working with absent provider metadata", async () => {
  await render()
  expect(host.textContent).not.toContain(divider)
  await fill("input[type=text]", "guest")
  await fill("input[type=password]", "test-password")
  await act(async () => button("Sign in")!.click())
  expect(login).toHaveBeenCalledWith("guest", "test-password")
  expect(success).toHaveBeenCalledOnce()
})

it("keeps password reset available for a local-only site", async () => {
  await render([])
  await fill("input[type=text]", "guest")
  await act(async () => button("Forgot password?")!.click())
  expect(host.textContent).not.toContain(divider)
  expect(button("Sign in with Hotel 0")).toBeUndefined()
  await act(async () => button("Send reset link")!.click())
  expect(requestPasswordReset).toHaveBeenCalledWith("guest")
  await act(async () => button("Back to sign in")!.click())
  expect(button("Forgot password?")).toBeDefined()
})

it("explains local paired-station credentials and central SSO when providers are absent", async () => {
  await render([])
  expect(host.textContent).toMatch(/paired station/i)
  expect(host.textContent).toMatch(/central sign-in/i)
  expect(callGuest).not.toHaveBeenCalled()
})

it("hides password reset when central sign-in is offered", async () => {
  await render(["maximus"])
  expect(button("Forgot password?")).toBeUndefined()
})

it.each(["cold", "session ended", "paired station", "start failed"])(
  "offers a single central login action on %s", async state => {
    const paired = state === "paired station"
    const info = {
      central_login: true,
      demo_mode: true,
      social_logins: paired ? [] : [{ name: "maximus", provider_name: "Hotel identity" }],
    }
    vi.mocked(getSiteInfo).mockResolvedValue(info)
    if (state === "session ended") sessionStorage.setItem("kamra_session_ended", "1")
    try {
      await act(async () => root.render(<Login onSuccess={success} />))
      const label = "Sign in with MAX\\MUS"
      if (state === "start failed") {
        vi.mocked(callGuest).mockRejectedValueOnce(new Error("unavailable"))
        await act(async () => button(label)?.click())
        expect(callGuest).toHaveBeenCalledExactlyOnceWith("kamra.public_api.start_social_login", { provider: "maximus" })
        expect(host.textContent).toContain("Sign-in failed")
      }
      expect(host.querySelectorAll("input, form, a, select")).toHaveLength(0)
      expect(host.textContent).not.toMatch(/forgot password|email and password|local username|demo accounts|system admin/i)
      expect(Array.from(host.querySelectorAll("button"), el => el.textContent)).toEqual([label])
      expect(button(label)?.disabled).toBe(paired)
      expect(host.querySelectorAll("p")).toHaveLength(1)
    } finally {
      sessionStorage.removeItem("kamra_session_ended")
    }
  },
)

it("shows a loading status while waiting for login policy", async () => {
  vi.mocked(getSiteInfo).mockReturnValueOnce(new Promise(() => {}))
  await act(async () => root.render(<Login onSuccess={success} />))
  expect(host.querySelector('[role="status"]')?.textContent).toBe("Loading sign-in options…")
  expect(host.querySelectorAll("input, form, button, a")).toHaveLength(0)
})

it("keeps local credentials hidden after a metadata request failure and retries discovery", async () => {
  const siteInfo = await vi.importActual<typeof import("../src/lib/siteInfo")>("../src/lib/siteInfo")
  vi.mocked(getSiteInfo).mockImplementation(siteInfo.getSiteInfo)
  vi.mocked(call).mockRejectedValueOnce(new Error("network unavailable")).mockResolvedValueOnce({
    central_login: true, demo_mode: false, social_logins: [{ name: "maximus", provider_name: "Hotel" }],
  })
  await act(async () => root.render(<Login onSuccess={success} />))
  expect(host.querySelectorAll("input, form, a")).toHaveLength(0)
  expect(host.textContent).not.toMatch(/forgot password|paired station|demo accounts/i)
  expect(host.querySelector('[role="status"]')?.textContent).toBe("Unable to load sign-in options.")
  expect(Array.from(host.querySelectorAll("button"), el => el.textContent)).toEqual(["Retry"])
  await act(async () => button("Retry")!.click())
  expect(call).toHaveBeenCalledTimes(2)
  expect(button("Sign in with MAX\\MUS")?.disabled).toBe(false)
  expect(host.querySelectorAll("input, form")).toHaveLength(0)
})

it("retries missing policy and keeps demo credentials hidden when central login is confirmed", async () => {
  const demo = { demo_mode: true, social_logins: [{ name: "maximus", provider_name: "Hotel" }] }
  vi.mocked(getSiteInfo).mockResolvedValueOnce(demo).mockResolvedValueOnce({ ...demo, central_login: true })
  await act(async () => root.render(<Login onSuccess={success} />))
  expect(host.querySelectorAll("input, form")).toHaveLength(0)
  expect(host.querySelector('[role="status"]')?.textContent).toBe("Unable to load sign-in options.")
  expect(Array.from(host.querySelectorAll("button"), el => el.textContent)).toEqual(["Retry"])

  await act(async () => button("Retry")!.click())
  expect(host.querySelectorAll("input, form")).toHaveLength(0)
  expect(Array.from(host.querySelectorAll("button"), el => el.textContent)).toEqual(["Sign in with MAX\\MUS"])
  expect(host.textContent).not.toMatch(/demo accounts/i)
})
