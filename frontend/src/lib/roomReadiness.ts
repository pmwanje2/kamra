export type RoomReadinessPolicy = "Warn only" | "Require ready"

export interface RoomReadinessRoom {
  name: string
  room_number: string
  housekeeping_status?: string | null
}

const HK_RANK_STANDARD: Record<string, number> = {
  Inspected: 0,
  Ready: 0,
  Clean: 1,
  Pickup: 2,
  Dirty: 3,
}

const HK_RANK_INSPECTED: Record<string, number> = {
  Inspected: 0,
  Ready: 0,
  Clean: 2,
  Pickup: 3,
  Dirty: 4,
}

export function isRoomStatusReady(status?: string | null, requiresInspection = false): boolean {
  if (!status) return false
  if (requiresInspection) return status === "Inspected" || status === "Ready"
  return status === "Clean" || status === "Inspected" || status === "Ready"
}

export function roomNeedsSupervisor(
  status?: string | null,
  policy?: string | null,
  requiresInspection = false,
): boolean {
  return policy === "Require ready" && !isRoomStatusReady(status, requiresInspection)
}

export function sortRoomsByReadiness<T extends RoomReadinessRoom>(
  rooms: readonly T[],
  requiresInspection = false,
): T[] {
  const rankMap = requiresInspection ? HK_RANK_INSPECTED : HK_RANK_STANDARD
  return [...rooms].sort((a, b) => {
    const ra = rankMap[a.housekeeping_status ?? ""] ?? 5
    const rb = rankMap[b.housekeeping_status ?? ""] ?? 5
    if (ra !== rb) return ra - rb
    return a.room_number.localeCompare(b.room_number, undefined, { numeric: true })
  })
}

export function roomReadinessTone(status?: string | null, requiresInspection = false): string {
  if (status === "Inspected" || status === "Ready") {
    return "border-info-line bg-info-subtle text-info-ink"
  }
  if (status === "Clean") {
    return requiresInspection
      ? "border-warning-line bg-warning-subtle text-warning-ink"
      : "border-success-line bg-success-subtle text-success-ink"
  }
  if (status === "Pickup") return "border-indigo-line bg-indigo-subtle text-indigo-ink"
  if (status === "Dirty") return "border-warning-line bg-warning-subtle text-warning-ink"
  if (status === "Out of Service") return "border-notice-line bg-notice-subtle text-notice-ink"
  if (status === "Out of Order") return "border-danger-line bg-danger-subtle text-danger-ink"
  return "border-line bg-canvas text-secondary-ink"
}
