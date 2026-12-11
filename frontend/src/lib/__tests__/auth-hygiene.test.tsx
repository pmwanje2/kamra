// @vitest-environment jsdom
import { act, useEffect, useState } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { AuthProvider, useAuth } from "../auth"
import {
  bindPropertyUser,
  clearCurrentProperty,
  getCurrentProperty,
  setCurrentProperty,
  subscribeSessionChange,
  validateCurrentProperty,
} from "../api"
import HkApp from "../../screens/HkApp"
import Login from "../../screens/Login"

vi.mock("../realtime", () => ({
  subscribeRealtime: () => () => undefined,
  useRealtime: () => undefined,
}))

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

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  FakeBroadcastChannel.instances.clear()
  FakeBroadcastChannel.sent = []
  localStorage.clear()
  sessionStorage.clear()
  delete (window as unknown as { csrf_token?: string }).csrf_token
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  vi.stubGlobal("BroadcastChannel", FakeBroadcastChannel)
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  localStorage.clear()
  sessionStorage.clear()
  delete (window as unknown as { csrf_token?: string }).csrf_token
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

it.each([
  ["HTTP 500", () => Promise.resolve(new Response("boom", { status: 500 }))],
  ["network error", () => Promise.reject(new TypeError("Failed to fetch"))],
] as const)(
  "signOut surfaces a clear error and keeps the user signed in on %s, then completes after retry",
  async (_kind, failLogout) => {
    let shouldFail = true
    let pendingSignOut: Promise<void> | undefined
    const assign = vi.fn()
    vi.stubGlobal("window", Object.create(window, { location: { value: { assign } } }))
    vi.stubGlobal("fetch", vi.fn((path: string) => {
      if (path.includes("kamra.api.whoami")) {
        return Promise.resolve(Response.json({
          message: { user: "alice@hotel.com", full_name: "Alice", roles: ["Front Desk"] },
        }))
      }
      if (path === "/api/method/logout") {
        return shouldFail ? failLogout() : Promise.resolve(Response.json({}))
      }
      return Promise.resolve(Response.json({ message: [] }))
    }))

    function Probe() {
      const { status, user, roles, signOut } = useAuth()
      return (
        <div>
          <span data-testid="status">{status}</span>
          <span data-testid="user">{user ?? "none"}</span>
          <span data-testid="roles">{roles.join(",")}</span>
          <button type="button" onClick={() => { pendingSignOut = signOut() }}>Sign out</button>
        </div>
      )
    }

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/"]}>
          <AuthProvider>
            <Routes>
              <Route path="/" element={<Probe />} />
              <Route path="/login" element={<div data-testid="login-route">LOGIN</div>} />
            </Routes>
          </AuthProvider>
        </MemoryRouter>,
      )
    })

    expect(host.querySelector('[data-testid="status"]')?.textContent).toBe("authed")
    expect(host.querySelector('[data-testid="user"]')?.textContent).toBe("Alice")

    await act(async () => {
      host.querySelector("button")!.click()
      await pendingSignOut
    })

    // User remains signed in and an accessible error alert is shown.
    expect(host.querySelector('[data-testid="status"]')?.textContent).toBe("authed")
    expect(host.querySelector('[data-testid="user"]')?.textContent).toBe("Alice")
    expect(host.querySelector('[data-testid="roles"]')?.textContent).toBe("Front Desk")
    expect(host.querySelector('[data-testid="login-route"]')).toBeNull()
    expect(assign).not.toHaveBeenCalled()
    const alert = host.querySelector('[role="alert"]')
    expect(alert).not.toBeNull()
    expect(alert?.textContent).toMatch(/sign out/i)

    // Dismissing hides the alert while keeping the session intact.
    const dismissBtn = Array.from(alert!.querySelectorAll("button")).find(b => /dismiss/i.test(b.textContent ?? ""))
    expect(dismissBtn).toBeDefined()
    await act(async () => dismissBtn!.click())
    expect(host.querySelector('[role="alert"]')).toBeNull()
    expect(host.querySelector('[data-testid="status"]')?.textContent).toBe("authed")

    // Subsequent successful signOut clears state and navigates to the unified seam.
    shouldFail = false
    await act(async () => {
      host.querySelector("button")!.click()
      await pendingSignOut
    })
    expect(host.querySelector('[data-testid="status"]')?.textContent).toBe("anon")
    expect(host.querySelector('[data-testid="user"]')?.textContent).toBe("none")
    expect(assign).toHaveBeenCalledExactlyOnceWith(UNIFIED_LOGOUT_SEAM)
  },
)

it("resets auth state, clears kamra_property, and unmounts stale screen state when another tab broadcasts logout", async () => {
  let activeUser = "alice@hotel.com"
  let activeName = "Alice"
  let whoamiCalls = 0
  let mounts = 0

  vi.stubGlobal("fetch", vi.fn((path: string) => {
    if (path.includes("kamra.api.whoami")) {
      whoamiCalls += 1
      return Promise.resolve(Response.json({
        message: { user: activeUser, full_name: activeName, roles: activeUser === "Guest" ? [] : ["Front Desk"] },
      }))
    }
    if (path.includes("kamra.api.csrf_token")) {
      return Promise.resolve(Response.json({ message: activeUser === "Guest" ? null : "tok-new" }))
    }
    if (path.includes("kamra.api.my_properties")) {
      return Promise.resolve(Response.json({
        message: [{ name: "Hotel Alpha", property_name: "Hotel Alpha", city: null, business_date: "2026-12-11", calendar_date: "2026-12-11" }],
      }))
    }
    return Promise.resolve(Response.json({ message: {} }))
  }))

  function Screen() {
    const { status, user } = useAuth()
    const [note, setNote] = useState("clean")
    useEffect(() => { mounts += 1 }, [])
    if (status !== "authed") return <div data-testid="anon-view">{status}</div>
    return (
      <div>
        <span data-testid="screen-user">{user}</span>
        <span data-testid="screen-note">{note}</span>
        <button type="button" onClick={() => setNote("Alice confidential folio")}>Dirty</button>
      </div>
    )
  }

  await act(async () => {
    root.render(
      <MemoryRouter>
        <AuthProvider>
          <Screen />
        </AuthProvider>
      </MemoryRouter>,
    )
  })

  expect(host.querySelector('[data-testid="screen-user"]')?.textContent).toBe("Alice")
  await act(async () => {
    setCurrentProperty("Hotel Alpha", { confirmed: true })
    host.querySelector("button")!.click()
  })
  expect(host.querySelector('[data-testid="screen-note"]')?.textContent).toBe("Alice confidential folio")
  expect(localStorage.getItem("kamra_property")).toBe("Hotel Alpha")
  expect(localStorage.getItem("kamra_property_user")).toBe("alice@hotel.com")
  const callsBeforeBroadcast = whoamiCalls

  // Tab 1 signs out and broadcasts on kamra-session.
  activeUser = "Guest"
  activeName = "Guest"
  const otherTab = new FakeBroadcastChannel("kamra-session")
  await act(async () => {
    otherTab.postMessage({ type: "logout", tabId: "tab-1", nonce: "lo-1" })
  })
  otherTab.close()

  await vi.waitFor(() => {
    expect(host.querySelector('[data-testid="anon-view"]')?.textContent).toBe("anon")
    expect(whoamiCalls).toBeGreaterThan(callsBeforeBroadcast)
  })
  expect(host.textContent).not.toContain("Alice confidential folio")
  expect(getCurrentProperty()).toBe("")
  expect(localStorage.getItem("kamra_property")).toBeNull()
  expect(localStorage.getItem("kamra_property_user")).toBeNull()
  expect(mounts).toBeGreaterThanOrEqual(2)
})

it("falls back to window storage events when BroadcastChannel is unavailable", async () => {
  vi.stubGlobal("BroadcastChannel", undefined)
  let activeUser = "alice@hotel.com"

  vi.stubGlobal("fetch", vi.fn((path: string) => {
    if (path.includes("kamra.api.whoami")) {
      return Promise.resolve(Response.json({
        message: { user: activeUser, full_name: activeUser === "Guest" ? "Guest" : "Alice", roles: activeUser === "Guest" ? [] : ["Front Desk"] },
      }))
    }
    return Promise.resolve(Response.json({ message: null }))
  }))

  function StatusProbe() {
    const { status, user } = useAuth()
    return <span data-testid="probe">{status}:{user ?? "none"}</span>
  }

  await act(async () => {
    root.render(
      <MemoryRouter>
        <AuthProvider>
          <StatusProbe />
        </AuthProvider>
      </MemoryRouter>,
    )
  })
  expect(host.querySelector('[data-testid="probe"]')?.textContent).toBe("authed:Alice")
  setCurrentProperty("Hotel Alpha", { confirmed: true })

  activeUser = "Guest"
  await act(async () => {
    window.dispatchEvent(new StorageEvent("storage", {
      key: "kamra_session_event",
      newValue: JSON.stringify({ type: "logout", tabId: "tab-1", nonce: "st-1" }),
    }))
  })

  await vi.waitFor(() => {
    expect(host.querySelector('[data-testid="probe"]')?.textContent).toBe("anon:none")
  })
  expect(localStorage.getItem("kamra_property")).toBeNull()
})

it("resets stale screen state and clears User A kamra_property when another tab switches to User B", async () => {
  let activeUser = "alice@hotel.com"
  let activeName = "Alice"
  let activeProps = [{ name: "Hotel Alpha", property_name: "Hotel Alpha", city: null, business_date: "2026-12-11", calendar_date: "2026-12-11" }]
  let mounts = 0

  vi.stubGlobal("fetch", vi.fn((path: string) => {
    if (path.includes("kamra.api.whoami")) {
      return Promise.resolve(Response.json({
        message: { user: activeUser, full_name: activeName, roles: ["Front Desk"] },
      }))
    }
    if (path.includes("kamra.api.csrf_token")) {
      return Promise.resolve(Response.json({ message: "tok-bob" }))
    }
    if (path.includes("kamra.api.my_properties")) {
      return Promise.resolve(Response.json({ message: activeProps }))
    }
    return Promise.resolve(Response.json({ message: {} }))
  }))

  function Screen() {
    const { user } = useAuth()
    const [draft, setDraft] = useState("clean")
    useEffect(() => { mounts += 1 }, [])
    return (
      <div>
        <span data-testid="who">{user}</span>
        <span data-testid="draft">{draft}</span>
        <button type="button" onClick={() => setDraft("Alice secret draft")}>Edit</button>
      </div>
    )
  }

  await act(async () => {
    root.render(
      <MemoryRouter>
        <AuthProvider>
          <Screen />
        </AuthProvider>
      </MemoryRouter>,
    )
  })

  await act(async () => {
    setCurrentProperty("Hotel Alpha", { confirmed: true })
    host.querySelector("button")!.click()
  })
  expect(host.querySelector('[data-testid="who"]')?.textContent).toBe("Alice")
  expect(host.querySelector('[data-testid="draft"]')?.textContent).toBe("Alice secret draft")
  expect(localStorage.getItem("kamra_property")).toBe("Hotel Alpha")
  expect(localStorage.getItem("kamra_property_user")).toBe("alice@hotel.com")

  // Tab 1 switches to Bob who only has access to Hotel Beta.
  activeUser = "bob@hotel.com"
  activeName = "Bob"
  activeProps = [{ name: "Hotel Beta", property_name: "Hotel Beta", city: null, business_date: "2026-12-11", calendar_date: "2026-12-11" }]
  const otherTab = new FakeBroadcastChannel("kamra-session")
  await act(async () => {
    otherTab.postMessage({ type: "login", tabId: "tab-1", nonce: "sw-1" })
  })
  otherTab.close()

  await vi.waitFor(() => {
    expect(host.querySelector('[data-testid="who"]')?.textContent).toBe("Bob")
  })
  expect(host.querySelector('[data-testid="draft"]')?.textContent).toBe("clean")
  expect(mounts).toBeGreaterThanOrEqual(2)
  expect(getCurrentProperty()).not.toBe("Hotel Alpha")
  expect(localStorage.getItem("kamra_property")).not.toBe("Hotel Alpha")
  expect(localStorage.getItem("kamra_property_user")).toBe("bob@hotel.com")
})

it("re-validates an unowned legacy kamra_property against my_properties so User B never inherits User A's property", async () => {
  localStorage.setItem("kamra_property", "Hotel Alpha")
  // No kamra_property_user key (legacy storage left behind by User A).

  vi.stubGlobal("fetch", vi.fn((path: string) => {
    if (path.includes("kamra.api.whoami")) {
      return Promise.resolve(Response.json({
        message: { user: "bob@hotel.com", full_name: "Bob", roles: ["Front Desk"] },
      }))
    }
    if (path.includes("kamra.api.my_properties")) {
      return Promise.resolve(Response.json({
        message: [{ name: "Hotel Beta", property_name: "Hotel Beta", city: null, business_date: "2026-12-11", calendar_date: "2026-12-11" }],
      }))
    }
    return Promise.resolve(Response.json({ message: {} }))
  }))

  function Probe() {
    const { status } = useAuth()
    return <span data-testid="st">{status}:{getCurrentProperty()}</span>
  }

  await act(async () => {
    root.render(
      <MemoryRouter>
        <AuthProvider>
          <Probe />
        </AuthProvider>
      </MemoryRouter>,
    )
  })

  expect(host.querySelector('[data-testid="st"]')?.textContent).toBe("authed:Hotel Beta")
  expect(getCurrentProperty()).toBe("Hotel Beta")
  expect(localStorage.getItem("kamra_property")).toBe("Hotel Beta")
  expect(localStorage.getItem("kamra_property_user")).toBe("bob@hotel.com")
})

it("hides all social login providers (including Google) and restores Forgot password? on a non-central paired browser", async () => {
  vi.stubGlobal("fetch", vi.fn((path: string) => {
    if (path.includes("kamra.public_api.site_info")) {
      return Promise.resolve(Response.json({
        message: {
          central_login: false,
          paired_floor_device: true,
          demo_mode: false,
          social_logins: [{ name: "google", provider_name: "Google" }],
        },
      }))
    }
    return Promise.resolve(Response.json({ message: {} }))
  }))

  await act(async () => {
    root.render(<Login onSuccess={vi.fn()} />)
  })

  expect(host.textContent).toMatch(/paired station/i)
  expect(host.textContent).not.toMatch(/Sign in with Google/i)
  expect(host.textContent).not.toMatch(/MAX\\MUS/i)
  expect(host.textContent).toMatch(/Forgot password\?/i)
})

it("signOut clears auth state and redirects when POST /api/method/logout returns HTTP 401 (expired session)", async () => {
  let pendingSignOut: Promise<void> | undefined
  const assign = vi.fn()
  vi.stubGlobal("window", Object.create(window, { location: { value: { assign } } }))
  vi.stubGlobal("fetch", vi.fn((path: string) => {
    if (path.includes("kamra.api.whoami")) {
      return Promise.resolve(Response.json({
        message: { user: "alice@hotel.com", full_name: "Alice", roles: ["Front Desk"] },
      }))
    }
    if (path === "/api/method/logout") {
      return Promise.resolve(new Response('{"exc_type":"SessionExpired"}', { status: 401 }))
    }
    return Promise.resolve(Response.json({ message: [] }))
  }))

  function Probe() {
    const { status, user, signOut } = useAuth()
    return (
      <div>
        <span data-testid="status">{status}</span>
        <span data-testid="user">{user ?? "none"}</span>
        <button type="button" onClick={() => { pendingSignOut = signOut() }}>Sign out</button>
      </div>
    )
  }

  await act(async () => {
    root.render(
      <MemoryRouter>
        <AuthProvider>
          <Probe />
        </AuthProvider>
      </MemoryRouter>,
    )
  })
  expect(host.querySelector('[data-testid="status"]')?.textContent).toBe("authed")

  await act(async () => {
    host.querySelector("button")!.click()
    await pendingSignOut
  })

  expect(host.querySelector('[data-testid="status"]')?.textContent).toBe("anon")
  expect(host.querySelector('[data-testid="user"]')?.textContent).toBe("none")
  expect(host.querySelector('[role="alert"]')).toBeNull()
  expect(assign).toHaveBeenCalledExactlyOnceWith(UNIFIED_LOGOUT_SEAM)
})

it("HkApp catches logout failures without unhandled rejection and displays an alert notice", async () => {
  const unhandled: unknown[] = []
  const onUnhandled = (reason: unknown) => { unhandled.push(reason) }
  const nodeProcess = (globalThis as unknown as {
    process?: {
      on: (event: string, listener: (reason: unknown) => void) => void
      off: (event: string, listener: (reason: unknown) => void) => void
    }
  }).process
  nodeProcess?.on("unhandledRejection", onUnhandled)
  try {
    const assign = vi.fn()
    vi.stubGlobal("window", Object.create(window, { location: { value: { assign } } }))
    vi.stubGlobal("fetch", vi.fn((path: string) => {
      if (path.includes("kamra.api.whoami")) {
        return Promise.resolve(Response.json({
          message: { user: "hk@hotel.com", full_name: "Housekeeper", roles: ["Housekeeping"] },
        }))
      }
      if (path.includes("kamra.api.hk_queue")) {
        return Promise.resolve(Response.json({ message: { tasks: [], rooms: [] } }))
      }
      if (path === "/api/method/logout") {
        return Promise.resolve(new Response("boom", { status: 500 }))
      }
      return Promise.resolve(Response.json({ message: {} }))
    }))

    await act(async () => {
      root.render(<HkApp />)
    })

    await vi.waitFor(() => {
      expect(host.querySelector('button[aria-label="Sign out"]')).not.toBeNull()
    })

    const signOutBtn = host.querySelector<HTMLButtonElement>('button[aria-label="Sign out"]')!
    await act(async () => {
      signOutBtn.click()
      await new Promise(resolve => setTimeout(resolve, 25))
    })

    const alert = host.querySelector('[role="alert"]')
    expect(alert).not.toBeNull()
    expect(alert?.textContent).toMatch(/Unable to sign out right now/i)
    expect(unhandled).toEqual([])
    expect(assign).not.toHaveBeenCalled()
    expect(host.querySelector('button[aria-label="Sign out"]')).not.toBeNull()
  } finally {
    nodeProcess?.off("unhandledRejection", onUnhandled)
  }
})

it("broadcasts cross-tab login without looping when AuthProvider cold-loads as User B after SSO (bypassing api.login)", async () => {
  clearCurrentProperty()
  localStorage.setItem("kamra_property", "Hotel Alpha")
  localStorage.setItem("kamra_property_user", "alice@hotel.com")

  const peerChannel = new FakeBroadcastChannel("kamra-session")
  const peerEvents: unknown[] = []
  peerChannel.addEventListener("message", ev => peerEvents.push(ev.data))

  vi.stubGlobal("fetch", vi.fn((path: string) => {
    if (path.includes("kamra.api.whoami")) {
      return Promise.resolve(Response.json({
        message: { user: "bob@hotel.com", full_name: "Bob", roles: ["Front Desk"] },
      }))
    }
    if (path.includes("kamra.api.csrf_token")) {
      return Promise.resolve(Response.json({ message: "tok-bob" }))
    }
    return Promise.resolve(Response.json({ message: [] }))
  }))

  function Probe() {
    const { status, user } = useAuth()
    return <span data-testid="sso-who">{status}:{user ?? "none"}</span>
  }

  try {
    await act(async () => {
      root.render(
        <MemoryRouter>
          <AuthProvider>
            <Probe />
          </AuthProvider>
        </MemoryRouter>,
      )
    })

    expect(host.querySelector('[data-testid="sso-who"]')?.textContent).toBe("authed:Bob")
    expect(localStorage.getItem("kamra_property")).toBeNull()
    expect(localStorage.getItem("kamra_property_user")).toBe("bob@hotel.com")

    expect(peerEvents).toEqual([
      expect.objectContaining({ type: "login" }),
    ])
    const rawEvent = localStorage.getItem("kamra_session_event")
    expect(rawEvent).not.toBeNull()
    expect(JSON.parse(rawEvent!)).toMatchObject({ type: "login" })

    const receivedKinds: string[] = []
    const unsub = subscribeSessionChange(kind => receivedKinds.push(kind))
    try {
      const forwarded = {
        ...(peerEvents[0] as Record<string, unknown>),
        tabId: "peer-tab-1",
        nonce: "sso-peer-1",
      }
      await act(async () => {
        peerChannel.postMessage(forwarded)
      })
      expect(receivedKinds).toEqual(["login"])
      expect(bindPropertyUser("bob@hotel.com")).toBe(false)
      const selfBroadcasts = FakeBroadcastChannel.sent.filter(
        entry => (entry.data as { tabId?: string })?.tabId !== "peer-tab-1",
      )
      expect(selfBroadcasts).toHaveLength(1)
    } finally {
      unsub()
    }
  } finally {
    peerChannel.close()
  }
})

it("survives SecurityError from restricted localStorage in api module init, bindPropertyUser, and validateCurrentProperty", async () => {
  clearCurrentProperty()
  const secErr = () => { throw new DOMException("Storage access denied", "SecurityError") }
  const getSpy = vi.spyOn(Storage.prototype, "getItem").mockImplementation(secErr)
  const setSpy = vi.spyOn(Storage.prototype, "setItem").mockImplementation(secErr)
  const remSpy = vi.spyOn(Storage.prototype, "removeItem").mockImplementation(secErr)

  try {
    vi.resetModules()
    const freshApi = await import("../api")
    expect(() => freshApi.bindPropertyUser("alice@hotel.com")).not.toThrow()
    expect(freshApi.validateCurrentProperty([{ name: "Hotel Alpha" }], "alice@hotel.com")).toBe("Hotel Alpha")

    expect(() => bindPropertyUser("alice@hotel.com")).not.toThrow()
    expect(validateCurrentProperty([{ name: "Hotel Alpha" }], "alice@hotel.com")).toBe("Hotel Alpha")
  } finally {
    getSpy.mockRestore()
    setSpy.mockRestore()
    remSpy.mockRestore()
  }
})

it("renders Login and completes sign-in when sessionStorage and localStorage throw SecurityError", async () => {
  const secErr = () => { throw new DOMException("Storage access denied", "SecurityError") }
  const getSpy = vi.spyOn(Storage.prototype, "getItem").mockImplementation(secErr)
  const setSpy = vi.spyOn(Storage.prototype, "setItem").mockImplementation(secErr)
  const remSpy = vi.spyOn(Storage.prototype, "removeItem").mockImplementation(secErr)

  try {
    vi.stubGlobal("fetch", vi.fn((path: string) => {
      if (path.includes("kamra.public_api.site_info")) {
        return Promise.resolve(Response.json({
          message: { central_login: false, paired_floor_device: false, demo_mode: false, social_logins: [] },
        }))
      }
      if (path === "/api/method/login") {
        return Promise.resolve(Response.json({ message: "Logged In" }))
      }
      return Promise.resolve(Response.json({ message: {} }))
    }))

    const onSuccess = vi.fn()
    await act(async () => {
      root.render(<Login onSuccess={onSuccess} />)
    })

    const userInput = host.querySelector<HTMLInputElement>('input[type="text"]')!
    const passInput = host.querySelector<HTMLInputElement>('input[type="password"]')!
    expect(userInput).not.toBeNull()
    expect(passInput).not.toBeNull()

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(userInput, "alice@hotel.com")
      userInput.dispatchEvent(new Event("input", { bubbles: true }))
    })
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(passInput, "secret-123")
      passInput.dispatchEvent(new Event("input", { bubbles: true }))
    })

    const submitBtn = host.querySelector<HTMLButtonElement>('button[type="submit"]')!
    expect(submitBtn.disabled).toBe(false)
    await act(async () => {
      submitBtn.click()
    })

    await vi.waitFor(() => {
      expect(onSuccess).toHaveBeenCalledOnce()
    })
  } finally {
    getSpy.mockRestore()
    setSpy.mockRestore()
    remSpy.mockRestore()
  }
})
