import {
  Fragment,
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react"

import {
  bindPropertyUser,
  clearCurrentProperty,
  isNetworkError,
  logout,
  myProperties,
  subscribeSessionChange,
  validateCurrentProperty,
  whoami,
} from "./api"
import { useT } from "./i18n"

// Single source of auth truth for the app. Any component reads it via useAuth();
// route guards (RequireAuth) redirect based on it, so the URL always reflects
// the real auth state.
type Status = "loading" | "anon" | "authed"

interface AuthValue {
  status: Status
  user: string | null
  proformaDeliveryOnly: boolean
  canManageApprovalPin: boolean
  roles: string[]
  signOutError?: string | null
  clearSignOutError?: () => void
  refresh: () => Promise<void>
  signOut: () => Promise<void>
}

const AuthCtx = createContext<AuthValue | null>(null)

export function useAuth(): AuthValue {
  const v = useContext(AuthCtx)
  if (!v) throw new Error("useAuth must be used within <AuthProvider>")
  return v
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const { t } = useT()
  const [status, setStatus] = useState<Status>("loading")
  const [user, setUser] = useState<string | null>(null)
  const [proformaDeliveryOnly, setProformaDeliveryOnly] = useState(false)
  const [canManageApprovalPin, setCanManageApprovalPin] = useState(false)
  const [roles, setRoles] = useState<string[]>([])
  const [signOutError, setSignOutError] = useState<string | null>(null)
  const [sessionKey, setSessionKey] = useState(0)
  const statusRef = useRef<Status>("loading")
  statusRef.current = status
  const userIdRef = useRef<string | null>(null)

  const clearSignOutError = useCallback(() => setSignOutError(null), [])

  const resetToAnon = useCallback((recordSessionEnded: boolean) => {
    const wasAuthed = statusRef.current === "authed"
    if (recordSessionEnded && wasAuthed) {
      try { sessionStorage.setItem("kamra_session_ended", "1") } catch { /* ignore */ }
    }
    clearCurrentProperty()
    try { sessionStorage.removeItem("kamra:app") } catch { /* ignore */ }
    userIdRef.current = null
    statusRef.current = "anon"
    setStatus("anon")
    setUser(null)
    setCanManageApprovalPin(false)
    setProformaDeliveryOnly(false)
    setRoles([])
    setSignOutError(null)
    if (wasAuthed) setSessionKey(k => k + 1)
  }, [])

  const refresh = useCallback(async () => {
    try {
      const w = await whoami()
      if (w.user === "Guest") {
        // the session really ended (not a network problem) - leave a note
        // for the login screen when it happened mid-work
        resetToAnon(true)
      } else {
        const previousUserId = userIdRef.current
        const userSwitched = previousUserId !== null && previousUserId !== w.user
        const needsPropertyValidation = bindPropertyUser(w.user)
        userIdRef.current = w.user
        if (needsPropertyValidation) {
          try {
            const props = await myProperties()
            if (userIdRef.current !== w.user) return
            if (Array.isArray(props)) validateCurrentProperty(props, w.user)
          } catch {
            // Keep unconfirmed so AppShell reconciles once connectivity returns.
          }
        }
        if (userSwitched) {
          try { sessionStorage.removeItem("kamra:app") } catch { /* ignore */ }
          setSignOutError(null)
          setSessionKey(k => k + 1)
        }
        statusRef.current = "authed"
        setStatus("authed")
        setUser(w.full_name || w.user)
        setCanManageApprovalPin(w.can_manage_approval_pin === true)
        setProformaDeliveryOnly(w.proforma_delivery_only === true)
        setRoles(w.roles)
      }
    } catch (e) {
      // an unreachable server is NOT a sign-out: keep the session and let
      // the connection banner + screen polling recover on their own
      if (isNetworkError(e)) {
        if (statusRef.current === "loading") setTimeout(refresh, 4000)
        return
      }
      resetToAnon(true)
    }
  }, [resetToAnon])

  useEffect(() => {
    void refresh()
  }, [refresh])

  // A stale/expired session surfaces as a 401/403 on some background call. The
  // api layer emits this event; we re-check and, if the session is really gone,
  // drop to anon so RequireAuth redirects to /login instead of leaving a dead
  // screen showing a 403.
  useEffect(() => {
    const onAuthError = () => {
      // only meaningful once we're past the initial load
      if (statusRef.current !== "loading") void refresh()
    }
    window.addEventListener("kamra:auth-error", onAuthError)
    return () => window.removeEventListener("kamra:auth-error", onAuthError)
  }, [refresh])

  // Cross-tab logout or user switch: wipe stale screen state immediately on
  // logout and re-check server identity so another tab's session change never
  // leaves User A's screen or property active.
  useEffect(() => {
    return subscribeSessionChange(kind => {
      if (kind === "logout") {
        resetToAnon(true)
      }
      void refresh()
    })
  }, [refresh, resetToAnon])

  const signOut = useCallback(async () => {
    setSignOutError(null)
    try {
      await logout({
        onConfirmed: () => {
          resetToAnon(false)
        },
      })
    } catch {
      setSignOutError(
        t("Unable to sign out right now. Your session may still be active. Please try again."),
      )
    }
  }, [resetToAnon, t])

  return (
    <AuthCtx.Provider
      value={{
        status,
        user,
        canManageApprovalPin,
        proformaDeliveryOnly,
        roles,
        signOutError,
        clearSignOutError,
        refresh,
        signOut,
      }}
    >
      {signOutError && (
        <div
          role="alert"
          className="fixed inset-x-0 top-0 z-[110] flex items-center justify-center gap-3 bg-danger-fill px-4 py-2 text-sm font-medium text-on-solid shadow"
        >
          <span>{signOutError}</span>
          <button
            type="button"
            onClick={clearSignOutError}
            className="rounded border border-on-solid/40 px-2 py-0.5 text-xs hover:bg-on-solid/10"
          >
            {t("Dismiss")}
          </button>
        </div>
      )}
      <Fragment key={sessionKey}>{children}</Fragment>
    </AuthCtx.Provider>
  )
}
