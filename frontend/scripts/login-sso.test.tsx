// @vitest-environment jsdom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import Login from "../src/screens/Login"
import { getSiteInfo } from "../src/lib/siteInfo"
import { login, requestPasswordReset } from "../src/lib/api"

vi.mock("../src/lib/siteInfo", () => ({ getSiteInfo: vi.fn(), versionLabel: () => null }))
vi.mock("../src/lib/api", () => ({ login: vi.fn(), requestPasswordReset: vi.fn() }))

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

async function render(urls?: string[]) {
  const social_logins = urls?.map((auth_url, i) => ({ name: String(i), provider_name: "Hotel " + i, auth_url }))
  vi.mocked(getSiteInfo).mockResolvedValue({ demo_mode: false, social_logins })
  await act(async () => root.render(<Login onSuccess={success} />))
}

function button(label: string) {
  return Array.from(host.querySelectorAll("button")).find(el => el.textContent === label)
}

it("offers each safe provider and navigates to its supplied URL", async () => {
  const urls = ["/oauth/start", "https://id.example/start", "http://localhost/start"]
  await render(urls)
  expect(host.textContent).toContain(divider)
  const assign = vi.fn()
  vi.stubGlobal("window", Object.create(window, { location: { value: { assign } } }))
  for (const [i, url] of urls.entries()) {
    button("Sign in with Hotel " + i)!.click()
    expect(assign).toHaveBeenLastCalledWith(url)
  }
  expect(login).not.toHaveBeenCalled()
})

it("omits unsafe destinations and the divider when no valid providers remain", async () => {
  await render(["javascript:alert(1)", "//outside.example", "/\\outside.example", "data:text/html,test"])
  expect(host.textContent).not.toContain("Sign in with Hotel")
  expect(host.textContent).not.toContain(divider)
})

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

it("keeps SSO out of the password reset flow", async () => {
  await render(["/authorize"])
  await fill("input[type=text]", "guest")
  await act(async () => button("Forgot password?")!.click())
  expect(host.textContent).not.toContain(divider)
  expect(button("Sign in with Hotel 0")).toBeUndefined()
  await act(async () => button("Send reset link")!.click())
  expect(requestPasswordReset).toHaveBeenCalledWith("guest")
  await act(async () => button("Back to sign in")!.click())
  expect(button("Sign in with Hotel 0")).toBeDefined()
})
