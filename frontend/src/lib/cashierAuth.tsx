import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react"
import { call, getCurrentProperty } from "./api"
import { useAuth } from "./auth"
import { serverError } from "./resource"
import { PinPad } from "../components/PinPad"
import { t as translate, useUILanguage } from "./i18n"

type PinStatus = {
  required: boolean
  has_pin: boolean
  must_reset: boolean
  locked: boolean
  unlocked: boolean
  /** How long an unlock lasts at this property (Settings → Finance). */
  unlock_minutes?: number
}

type CashierAuth = {
  status: PinStatus | null
  refresh: () => Promise<void>
  /** Ensure unlock window; opens PinPad if needed. Resolves when ready. */
  ensureUnlocked: (transactionProperty?: string) => Promise<void>
  /** Legacy helper: returns pin string only when still needed per-call. */
  withPin: <T>(fn: (pin?: string) => Promise<T>, forwardEnteredPin?: boolean) => Promise<T>
}

type PropertyAuth = {
  authenticated: boolean
  statuses: Record<string, PinStatus | null>
  readStatus: (property: string) => Promise<PinStatus>
  ensureUnlocked: (property: string) => Promise<string | undefined>
}

const Ctx = createContext<PropertyAuth | null>(null)

export function CashierAuthProvider({ children }: { children: ReactNode }) {
  useUILanguage()
  // the PIN status belongs to a signed-in user: asking before login only
  // earns a 403 from the server
  const { status: authStatus } = useAuth()
  const [statuses, setStatuses] = useState<Record<string, PinStatus | null>>({})
  const pending = useRef(new Map<string, Promise<PinStatus>>())
  const unlockQueue = useRef(Promise.resolve())
  const [padMode, setPadMode] = useState<"unlock" | "enroll" | "confirm">("unlock")
  const [newPin, setNewPin] = useState("")
  const [padError, setPadError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [waiter, setWaiter] = useState<{
    property: string
    status: PinStatus
    resolve: (pin: string) => void
    reject: (e: Error) => void
  } | null>(null)

  const readStatus = useCallback((property: string) => {
    const existing = pending.current.get(property)
    if (existing) return existing
    const request = call<PinStatus>("kamra.api.cashier_pin_status", { property })
      .then(s => {
        setStatuses(prev => ({ ...prev, [property]: s }))
        return s
      })
      .catch(error => {
        setStatuses(prev => ({ ...prev, [property]: null }))
        throw error
      })
      .finally(() => pending.current.delete(property))
    pending.current.set(property, request)
    return request
  }, [])

  useEffect(() => {
    if (authStatus !== "authed") setStatuses({})
  }, [authStatus])

  const onSubmit = useCallback(
    async (pin: string, currentPassword?: string) => {
      if (!waiter) return
      if (padMode === "enroll") {
        setNewPin(pin)
        setPadError(null)
        setPadMode("confirm")
        return
      }
      if (padMode === "confirm" && pin !== newPin) {
        setNewPin("")
        setPadMode("enroll")
        setPadError(translate("PINs do not match."))
        return
      }
      setBusy(true)
      setPadError(null)
      try {
        if (padMode === "confirm") {
          await call("kamra.api.set_cashier_pin", { pin, current_password: currentPassword })
          setNewPin("")
          setPadMode("unlock")
        }
        await call("kamra.api.verify_cashier_pin", { property: waiter.property, pin })
        await readStatus(waiter.property)
        setWaiter(null)
        waiter.resolve(pin)
      } catch (e) {
        setPadError(serverError(e))
      } finally {
        setBusy(false)
      }
    },
    [padMode, newPin, readStatus, waiter],
  )

  const ensureUnlocked = useCallback((property: string) => {
    // One PIN dialog at a time. Bind verification to the transaction that opened it.
    const attempt = unlockQueue.current.then(async () => {
      const status = await readStatus(property)
      if (!status.required || status.unlocked) return
      if (status.locked) throw new Error("PIN locked - try again later.")
      setNewPin("")
      setPadMode(status.has_pin && !status.must_reset ? "unlock" : "enroll")
      setPadError(null)
      return new Promise<string>((resolve, reject) => setWaiter({ property, status, resolve, reject }))
    })
    unlockQueue.current = attempt.then(() => {}, () => {})
    return attempt
  }, [readStatus])

  return (
    <Ctx.Provider value={{ authenticated: authStatus === "authed", statuses, readStatus, ensureUnlocked }}>
      {children}
      <PinPad
        open={!!waiter}
        mode={padMode}
        title={padMode === "confirm" ? translate("Confirm PIN")
          : padMode === "enroll" ? translate("Set your cashier PIN") : translate("Cashier PIN")}
        subtitle={
          (padMode === "confirm" ? translate("Enter your new PIN again.")
            : padMode === "enroll"
            ? translate("4-8 digits. Required for money actions at this property.")
            : translate("Unlocks your till for {v0} minutes.", { v0: String(waiter?.status.unlock_minutes ?? 15) }))
        }
        error={padError}
        busy={busy}
        requirePassword={padMode === "confirm"}
        onSubmit={onSubmit}
        onClose={() => {
          setNewPin("")
          waiter?.reject(new Error("PIN entry cancelled."))
          setWaiter(null)
        }}
      />
    </Ctx.Provider>
  )
}

export function useCashierAuth(transactionProperty?: string): CashierAuth {
  const ctx = useContext(Ctx)
  const property = transactionProperty ?? (ctx ? getCurrentProperty() : "")
  const readStatus = ctx?.readStatus
  const unlock = ctx?.ensureUnlocked
  const refresh = useCallback(async () => {
    if (property && readStatus) await readStatus(property).catch(() => {})
  }, [property, readStatus])
  useEffect(() => {
    if (ctx?.authenticated) void refresh()
  }, [ctx?.authenticated, refresh])
  const ensureUnlocked = useCallback(async (targetProperty = property) => {
    if (!unlock) return
    if (!targetProperty) throw new Error(translate("Select a property."))
    await unlock(targetProperty)
  }, [property, unlock])
  const withPin = useCallback(async <T,>(fn: (pin?: string) => Promise<T>, forwardEnteredPin = false) => {
    if (forwardEnteredPin && unlock && property) return fn(await unlock(property))
    await ensureUnlocked()
    return fn(undefined)
  }, [ensureUnlocked, unlock, property])
  return { status: ctx?.statuses[property] ?? null, refresh, ensureUnlocked, withPin }
}
