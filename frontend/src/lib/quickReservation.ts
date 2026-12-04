import { useMemo } from "react"
import { isPhoneComplete } from "./phone"
import type { Choice } from "./money"
import type { BookingInitial } from "../AppShell"
import type { BookingOptions, Quote } from "./api"
import { nightsBetween, shiftDate, todayPlus } from "./stay"

export interface FixedRate {
  amount: number
  currency: string
  basis: "inclusive" | "exclusive"
  reason_code: string
  note: string
}
export interface PriceCurrency {
  currency: string
  status: string
  rate?: number
}
export interface Options extends BookingOptions {
  price_currencies?: PriceCurrency[]
  salutations?: (Choice | string)[]
  origin_codes?: (Choice | string)[]
  reservation_statuses?: (Choice | string)[]
  statuses?: string[]
  sources?: (Choice | string)[]
  rates_include_tax?: boolean
  assign_room_on_booking?: boolean
}
export interface Preview {
  total_quote_currency?: number
  total_home?: number
  reduction_pct?: number
  raise_pct?: number
  needs_supervisor?: boolean
  supervisors?: { user: string; full_name: string }[]
  approval_waived_by_policy?: boolean
  raise_allowed?: boolean
  message?: string
  difference?: number
}
export function choices(rows?: (Choice | string)[]): Choice[] {
  return (rows ?? []).map((row) => (typeof row === "string" ? { value: row, label: row } : row))
}
export type QuickQuote = Omit<Quote, "fixed_rate"> & { fixed_rate?: Preview }
export interface Line {
  id: number
  room_type: string
  room: string
  rate_plan: string
  meal_plan: string
  adults: number
  children: number
  fixed_rate?: FixedRate
  supervisor: string
  pin: string
}
export function newStay(initial: BookingInitial) {
  const date = initial.date || todayPlus(0)
  const first: Line = {
    id: 1,
    room_type: initial.room_type || "",
    room: initial.room || "",
    adults: initial.adults ?? 2,
    children: initial.children ?? 0,
    rate_plan: "",
    meal_plan: "",
    supervisor: "",
    pin: "",
  }
  return {
    mode: initial.walkIn ? "Walk-in" : "Confirm",
    check_in_date: date,
    check_out_date: shiftDate(date, initial.nights || 1),
    check_in_time: "",
    check_out_time: "",
    rooms: [first],
    status: "Confirmed",
    source: "",
    guest: initial.guest || "",
    guest_name: initial.guest_name || "",
    salutation: initial.salutation || "",
    phone: initial.phone || "",
    email: "",
    vip: false,
    company: "",
    travel_agent: "",
    group_name: "",
    notes: "",
    market_segment: "",
    eta: "",
    id_number: "",
    id_type: "",
    payment_mode: "",
    payment_amount: 0,
    currency: "",
    quote_id: "",
    discount_value: 0,
    discount_reason: "",
  }
}
export type Stay = ReturnType<typeof newStay>
export function usePriceCurrencies(options: Options | null, home: string) {
  return useMemo(
    () => options?.price_currencies ?? [{ currency: home, status: "Available", rate: 1 }],
    [options, home],
  )
}
export function fixedArgs(f?: FixedRate) {
  return f
    ? {
        fixed_rate_amount: f.amount,
        fixed_rate_currency: f.currency,
        fixed_rate_basis: f.basis,
        fixed_rate_reason_code: f.reason_code || undefined,
        fixed_rate_note: f.note || undefined,
      }
    : {}
}
export function needsRateReason(p?: Preview) {
  return !!(
    p?.approval_waived_by_policy ||
    p?.difference ||
    p?.reduction_pct ||
    p?.raise_pct ||
    p?.needs_supervisor
  )
}
export function rateProblem(line: Line, p?: Preview) {
  if (!line.fixed_rate) return ""
  if (!p || typeof p !== "object" || !(line.fixed_rate.amount > 0)) return "Wait for the fixed rate quote."
  if (p.raise_allowed === false) return p.message || "Rate exceeds the desk limit."
  if (p.needs_supervisor && !(line.supervisor && line.pin.trim())) return "Manager sign-off required."
  if (needsRateReason(p) && !(line.fixed_rate.reason_code && line.fixed_rate.note.trim()))
    return "Enter a rate reason and note."
  if (!Number.isFinite(p.total_home) || !Number.isFinite(p.total_quote_currency))
    return "Wait for the fixed rate quote."
  return ""
}
export function quoteArgs(property: string, s: Stay, r: Line) {
  return {
    property,
    check_in_date: s.check_in_date,
    check_out_date: s.check_out_date,
    check_in_time: s.check_in_time || undefined,
    check_out_time: s.check_out_time || undefined,
    company: s.company || undefined,
    travel_agent: s.travel_agent || undefined,
    room_type: r.room_type,
    adults: r.adults,
    children: r.children,
    meal_plan: r.meal_plan || undefined,
    rate_plan: r.rate_plan || undefined,
    ...fixedArgs(r.fixed_rate),
    ...(s.rooms.length === 1 && !r.fixed_rate && s.discount_value
      ? { discount_type: "Percent", discount_value: s.discount_value, discount_reason: s.discount_reason }
      : {}),
  }
}
export function bookingRequest(property: string, s: Stay) {
  const rooms = s.rooms.map((r) => ({
    room_type: r.room_type,
    room: r.room || undefined,
    rate_plan: r.rate_plan || undefined,
    meal_plan: r.meal_plan || undefined,
    count: 1,
    adults: r.adults,
    children: r.children,
    ...fixedArgs(r.fixed_rate),
    supervisor_user: r.supervisor || undefined,
    supervisor_pin: r.pin || undefined,
  }))
  const guest = {
    guest_name: s.guest_name.trim(),
    guest: s.guest || undefined,
    phone: s.phone || undefined,
    salutation: s.salutation || undefined,
    email: s.email || undefined,
    source: s.source || undefined,
    market_segment: s.market_segment || undefined,
    instructions: s.notes ? [{ department: "Front Desk", instruction: s.notes }] : undefined,
    stay_details: s.eta ? { arrival_datetime: s.check_in_date + " " + s.eta } : undefined,
  }
  if (rooms.length > 1)
    return {
      method: "kamra.api.create_group_booking",
      args: {
        property,
        ...guest,
        group_name: s.group_name || guest.guest_name,
        rate_plan: rooms[0].rate_plan,
        status: s.mode === "Hold" ? "Held" : s.status,
        company: s.company || undefined,
        travel_agent: s.travel_agent || undefined,
        check_in_date: s.check_in_date,
        check_out_date: s.check_out_date,
        rooms,
      },
    }
  const r = s.rooms[0]
  const args = {
    ...quoteArgs(property, s, r),
    ...guest,
    room: r.room || undefined,
    supervisor_user: r.supervisor || undefined,
    supervisor_pin: r.pin || undefined,
  }
  if (s.mode === "Walk-in")
    return {
      method: "kamra.api.walk_in",
      args: {
        ...args,
        id_type: s.id_type || undefined,
        id_number: s.id_number || undefined,
        payment_mode: s.payment_amount ? s.payment_mode : undefined,
        payment_amount: s.payment_amount,
        currency: s.currency || undefined,
        quote_id: s.quote_id || undefined,
      },
    }
  return {
    method: "kamra.api.create_booking",
    args: { ...args, status: s.mode === "Hold" ? "Held" : s.status },
  }
}
export function handoff(s: Stay) {
  const r = s.rooms[0]
  return {
    room_type: r.room_type,
    room: r.room,
    rate_plan: r.rate_plan,
    meal_plan: r.meal_plan,
    adults: r.adults,
    children: r.children,
    fixed_rate: r.fixed_rate,
    company: s.company,
    travel_agent: s.travel_agent,
    market_segment: s.market_segment,
    group_name: s.group_name,
    extra_rooms: s.rooms.slice(1).map((line) => ({
      room_type: line.room_type,
      room: line.room,
      adults: line.adults,
      children: line.children,
      rate_plan: line.rate_plan,
      meal_plan: line.meal_plan,
      fixed_rate: line.fixed_rate,
      guest_name: "",
      count: 1,
    })),
    email: s.email,
    check_in_time: s.check_in_time,
    check_out_time: s.check_out_time,
    mode: "full",
    date: s.check_in_date,
    nights: nightsBetween(s.check_in_date, s.check_out_date),
    walkIn: s.mode === "Walk-in",
    guest: s.guest,
    guest_name: s.guest_name,
    phone: s.phone,
    salutation: s.salutation,
  }
}
export function preferFull(viewer: string) {
  try {
    return localStorage.getItem("kamra:full-booking:" + viewer) === "1"
  } catch {
    return false
  }
}
export function setPreferFull(viewer: string, value: boolean) {
  try {
    localStorage.setItem("kamra:full-booking:" + viewer, value ? "1" : "0")
  } catch {
    /* storage disabled */
  }
}

export function validateStay(s: Stay, options: Options | null) {
  const issues: [string, string][] = []
  if (!s.guest_name.trim()) issues.push(["booking-guest", "Enter the guest name."])
  if (s.phone && !isPhoneComplete(s.phone, options?.property?.country))
    issues.push(["booking-phone", "Enter a valid guest phone."])
  if (s.mode === "Walk-in" && !s.rooms[0].room) issues.push(["", "Select a room."])
  if (
    s.rooms.some(
      (r) => !r.room_type || r.adults < 1 || r.children < 0 || (options?.rate_plan_required && !r.rate_plan),
    )
  )
    issues.push(["", "Check room details."])
  if (s.check_in_date >= s.check_out_date) issues.push(["", "Check-out must follow check-in."])
  if (
    s.rooms.length === 1 &&
    !s.rooms[0].fixed_rate &&
    s.discount_value &&
    (s.discount_value < 0 || s.discount_value > 100 || !s.discount_reason)
  )
    issues.push(["", "Check the discount and reason."])
  if (s.email.trim() && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(s.email.trim()))
    issues.push(["booking-email", "Enter a valid email address."])
  return issues
}
