// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { getCurrentProperty, logout, setCurrentProperty } from "../src/lib/api"

const UNIFIED_LOGOUT_SEAM = "/login?redirect-to=/hotel&signed-out=1"

class FakeBroadcastChannel {
  static instances = new Set<FakeBroadcastChannel>()
  static sent: { name: string; data: unknown }[] = []
  readonly name: string
  private listeners = new Set<(event: MessageEvent) => void>()

  constructor(name: string) {
    this.name = name
    FakeBroadcastChannel.instances.add(this)
  }

  postMessage(data: unknown) {
    FakeBroadcastChannel.sent.push({ name: this.name, data })
    for (const peer of FakeBroadcastChannel.instances) {
      if (peer !== this && peer.name === this.name) {
        const evt = new MessageEvent("message", { data })
        peer.listeners.forEach(fn => fn(evt))
      }
    }
  }

  addEventListener(type: string, fn: (event: MessageEvent) => void) {
    if (type === "message") this.listeners.add(fn)
  }

  removeEventListener(type: string, fn: (event: MessageEvent) => void) {
    if (type === "message") this.listeners.delete(fn)
  }

  close() {
    FakeBroadcastChannel.instances.delete(this)
    this.listeners.clear()
  }
}

beforeEach(() => {
  FakeBroadcastChannel.instances.clear()
  FakeBroadcastChannel.sent = []
  localStorage.clear()
  sessionStorage.clear()
  vi.stubGlobal("BroadcastChannel", FakeBroadcastChannel)
})

afterEach(() => {
  localStorage.clear()
  sessionStorage.clear()
  delete (window as unknown as { csrf_token?: string }).csrf_token
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

it("completes server logout first, clears local state, broadcasts sign-out, and navigates to the unified /login seam without fetching site_info or a Keycloak URL", async () => {
  setCurrentProperty("Tankhill Inn", { confirmed: true })
  localStorage.setItem("kamra_property_user", "alice@hotel.com")

  const assign = vi.fn()
  const dispatchEvent = vi.fn()
  vi.stubGlobal("window", Object.create(window, {
    location: { value: { assign } },
    dispatchEvent: { value: dispatchEvent },
  }))
  ;(window as unknown as { csrf_token?: string }).csrf_token = "tok-initial"

  let finish!: (value: Response) => void
  const fetchSpy = vi.fn((path: string) => {
    if (path === "/api/method/logout") {
      return new Promise<Response>(resolve => { finish = resolve })
    }
    return Promise.resolve(Response.json({ message: { demo_mode: false } }))
  })
  vi.stubGlobal("fetch", fetchSpy)

  const pending = logout()
  await vi.waitFor(() =>
    expect(fetchSpy).toHaveBeenCalledWith("/api/method/logout", expect.objectContaining({ method: "POST" })),
  )
  // Before server logout resolves: no navigation, no broadcast, local state untouched.
  expect(assign).not.toHaveBeenCalled()
  expect(FakeBroadcastChannel.sent).toEqual([])
  expect(localStorage.getItem("kamra_property")).toBe("Tankhill Inn")

  finish(Response.json({}))
  expect(await pending).toBe(true)

  // Never calls site_info or builds a direct Keycloak URL.
  expect(fetchSpy).not.toHaveBeenCalledWith(expect.stringContaining("site_info"), expect.anything())
  expect(assign).toHaveBeenCalledExactlyOnceWith(UNIFIED_LOGOUT_SEAM)
  expect(assign.mock.calls[0][0]).not.toMatch(/openid-connect|keycloak|https?:\/\//i)

  // Local state cleared and sign-out broadcast emitted after server confirmation.
  expect(getCurrentProperty()).toBe("")
  expect(localStorage.getItem("kamra_property")).toBeNull()
  expect(localStorage.getItem("kamra_property_user")).toBeNull()
  expect((window as unknown as { csrf_token?: string }).csrf_token).toBeUndefined()
  expect(FakeBroadcastChannel.sent).toEqual([
    expect.objectContaining({
      name: "kamra-session",
      data: expect.objectContaining({ type: "logout" }),
    }),
  ])
  expect(localStorage.getItem("kamra_session_event")).toContain('"logout"')
})

it.each([
  ["HTTP 500", () => Promise.resolve(new Response("server error", { status: 500 }))],
  ["HTTP 403", () => Promise.resolve(new Response("forbidden", { status: 403 }))],
  ["network error", () => Promise.reject(new TypeError("Failed to fetch"))],
] as const)(
  "rejects without navigating, clearing state, broadcasting, or emitting kamra:auth-error on %s",
  async (_label, respond) => {
    setCurrentProperty("Tankhill Inn", { confirmed: true })
    localStorage.setItem("kamra_property_user", "alice@hotel.com")

    const assign = vi.fn()
    const dispatched: string[] = []
    vi.stubGlobal("window", Object.create(window, {
      location: { value: { assign } },
      dispatchEvent: { value: vi.fn((ev: Event) => { dispatched.push(ev.type); return true }) },
    }))
    ;(window as unknown as { csrf_token?: string }).csrf_token = "tok-active"

    const fetchSpy = vi.fn((path: string) =>
      path === "/api/method/logout"
        ? respond()
        : Promise.resolve(Response.json({ message: { demo_mode: false } })),
    )
    vi.stubGlobal("fetch", fetchSpy)

    await expect(logout()).rejects.toThrow()
    expect(fetchSpy).toHaveBeenCalledWith("/api/method/logout", expect.objectContaining({ method: "POST" }))
    expect(fetchSpy).not.toHaveBeenCalledWith(expect.stringContaining("site_info"), expect.anything())
    expect(assign).not.toHaveBeenCalled()
    expect(FakeBroadcastChannel.sent).toEqual([])
    expect(localStorage.getItem("kamra_property")).toBe("Tankhill Inn")
    expect((window as unknown as { csrf_token?: string }).csrf_token).toBe("tok-active")
    expect(dispatched).not.toContain("kamra:auth-error")
  },
)

it("refreshes a stale CSRF token once on POST /api/method/logout and completes unified seam redirect", async () => {
  const assign = vi.fn()
  vi.stubGlobal("window", Object.create(window, { location: { value: { assign } } }))
  ;(window as unknown as { csrf_token?: string }).csrf_token = "tok-stale"

  let logoutCalls = 0
  const fetchSpy = vi.fn((path: string) => {
    if (path === "/api/method/logout") {
      logoutCalls += 1
      if (logoutCalls === 1) {
        return Promise.resolve(new Response('{"exc_type":"CSRFTokenError"}', { status: 400 }))
      }
      return Promise.resolve(Response.json({}))
    }
    if (path === "/api/method/kamra.api.csrf_token") {
      return Promise.resolve(Response.json({ message: "tok-fresh" }))
    }
    return Promise.resolve(Response.json({ message: { demo_mode: false } }))
  })
  vi.stubGlobal("fetch", fetchSpy)

  expect(await logout()).toBe(true)
  expect(logoutCalls).toBe(2)
  expect(assign).toHaveBeenCalledExactlyOnceWith(UNIFIED_LOGOUT_SEAM)
})

it("treats HTTP 401 on POST /api/method/logout as an already-ended session, clears local state, broadcasts sign-out, and redirects to the unified /login seam", async () => {
  setCurrentProperty("Tankhill Inn", { confirmed: true })
  localStorage.setItem("kamra_property_user", "alice@hotel.com")
  sessionStorage.setItem("kamra:app", "pms")

  const assign = vi.fn()
  const dispatched: string[] = []
  vi.stubGlobal("window", Object.create(window, {
    location: { value: { assign } },
    dispatchEvent: { value: vi.fn((ev: Event) => { dispatched.push(ev.type); return true }) },
  }))
  ;(window as unknown as { csrf_token?: string }).csrf_token = "tok-expired"

  const onConfirmed = vi.fn()
  const fetchSpy = vi.fn((path: string) => {
    if (path === "/api/method/logout") {
      return Promise.resolve(new Response('{"exc_type":"SessionExpired"}', { status: 401 }))
    }
    return Promise.resolve(Response.json({ message: {} }))
  })
  vi.stubGlobal("fetch", fetchSpy)

  expect(await logout({ onConfirmed })).toBe(true)
  expect(fetchSpy).toHaveBeenCalledWith("/api/method/logout", expect.objectContaining({ method: "POST" }))
  expect(onConfirmed).toHaveBeenCalledOnce()
  expect(getCurrentProperty()).toBe("")
  expect(localStorage.getItem("kamra_property")).toBeNull()
  expect(localStorage.getItem("kamra_property_user")).toBeNull()
  expect(sessionStorage.getItem("kamra:app")).toBeNull()
  expect((window as unknown as { csrf_token?: string }).csrf_token).toBeUndefined()
  expect(FakeBroadcastChannel.sent).toEqual([
    expect.objectContaining({
      name: "kamra-session",
      data: expect.objectContaining({ type: "logout" }),
    }),
  ])
  expect(localStorage.getItem("kamra_session_event")).toContain('"logout"')
  expect(assign).toHaveBeenCalledExactlyOnceWith(UNIFIED_LOGOUT_SEAM)
  expect(dispatched).not.toContain("kamra:auth-error")
})
