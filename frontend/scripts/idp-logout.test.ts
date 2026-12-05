// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest"
import { logout } from "../src/lib/api"
import { getSiteInfo } from "../src/lib/siteInfo"

vi.mock("../src/lib/siteInfo", () => ({ getSiteInfo: vi.fn() }))
afterEach(() => vi.unstubAllGlobals())

it.each([
  [null, false],
  ["https://id.example/realms/staff/protocol/openid-connect/logout", true],
  ["http://localhost:9000/logout", true],
  ["http://127.0.0.1/logout", true],
  ["javascript:void(0)", false],
  ["http://id.example/logout", false],
  ["https://user@id.example/logout", false],
  ["https://:password@id.example/logout", false],
  [String.raw`https://id.example\logout`, false],
  ["//id.example/logout", false],
  ["/logout", false],
] as const)(
  "completes local logout before navigating to the configured endpoint (%s)", async (endpoint, shouldNavigate) => {
    vi.mocked(getSiteInfo).mockResolvedValue({ demo_mode: false, idp_logout_url: endpoint })
    const assign = vi.fn()
    vi.stubGlobal("window", { location: { assign }, dispatchEvent: vi.fn() })
    let finish!: (value: Response) => void
    const fetch = vi.fn((path: string) => path === "/api/method/logout"
      ? new Promise<Response>(resolve => { finish = resolve })
      : Promise.resolve(Response.json({})))
    vi.stubGlobal("fetch", fetch)
    const pending = logout()
    await vi.waitFor(() => expect(fetch).toHaveBeenCalledWith("/api/method/logout", expect.objectContaining({ method: "POST" })))
    expect(assign).not.toHaveBeenCalled()
    finish(Response.json({}))
    expect(await pending).toBe(shouldNavigate)
    if (shouldNavigate) expect(assign).toHaveBeenCalledExactlyOnceWith(endpoint)
    else expect(assign).not.toHaveBeenCalled()
  },
)
