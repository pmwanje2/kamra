// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest"
import { logout } from "../src/lib/api"
import { getSiteInfo } from "../src/lib/siteInfo"

vi.mock("../src/lib/siteInfo", () => ({ getSiteInfo: vi.fn() }))
afterEach(() => vi.unstubAllGlobals())

it.each([null, "https://id.example/realms/staff/protocol/openid-connect/logout"])(
  "completes local logout before navigating to the configured endpoint (%s)", async endpoint => {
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
    await pending
    if (endpoint) expect(assign).toHaveBeenCalledExactlyOnceWith(endpoint)
    else expect(assign).not.toHaveBeenCalled()
  },
)
