export function cn(...classes: Array<string | false | null | undefined>) {
  return classes.filter(Boolean).join(" ")
}

const ENTITIES: Record<string, string> = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " " }

/** Plain text of a server message that may carry HTML. A single
 *  /<[^>]+>/ pass can leave a tag behind from nested input ("<scr<b>ipt"),
 *  so strip until nothing changes, then drop any stray angle bracket. What the
 *  server escaped is decoded last and once: "A&amp;B" was typed as "A&B".
 *  Only ever render the result as text, never as HTML. */
export function htmlToText(s: string): string {
  let out = s
  let prev: string
  do {
    prev = out
    out = out.replace(/<[^<>]*>/g, "")
  } while (out !== prev)
  return out.replace(/[<>]/g, "").replace(/&(amp|lt|gt|quot|apos|nbsp);/g, (_, name) => ENTITIES[name])
}

/** Format a civil date without converting it through a timezone. */
export function formatDate(iso: unknown): string {
  const parts = /^(\d{4})-(\d\d)-(\d\d)$/.exec(String(iso ?? ""))
  if (!parts) return "–"
  const format = (window as Window & { kamra_date_format?: string }).kamra_date_format || "yyyy-mm-dd"
  return format.toLowerCase().replace(/yyyy|mm|dd/g, token => parts[{yyyy: 1, mm: 2, dd: 3}[token]!])
}

/** Format a server timestamp ("YYYY-MM-DD HH:MM:SS.ffffff" or ISO) to civil
 *  date + HH:MM without exposing seconds or microseconds. */
export function formatDateTime(iso: unknown): string {
  const raw = String(iso ?? "").trim()
  if (!raw) return "–"
  const parts = /^(\d{4}-\d\d-\d\d)(?:[T ](\d\d:\d\d)(?::\d\d(?:\.\d+)?)?)?/.exec(raw)
  if (!parts) return raw
  const day = formatDate(parts[1])
  return parts[2] ? `${day} ${parts[2]}` : day
}

export function roomLabel(row: { room_number?: string | null }): string {
  return row.room_number || "–"
}

/** Legacy links are either the room number itself or property-room number. */
export function roomNumberFromKey(room: string, property: string): string {
  const prefix = `${property}-`
  return property && room.startsWith(prefix) ? room.slice(prefix.length) : room
}
