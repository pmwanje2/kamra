export function safeAuthUrl(url: unknown): url is string {
  if (typeof url !== "string" || /[\s\\\x00-\x1f]/.test(url)) return false
  if (!/^https?:\/\//i.test(url)) return false
  try {
    const { protocol, hostname, username, password } = new URL(url)
    if (username || password) return false
    return protocol === "https:" || (protocol === "http:" && ["localhost", "127.0.0.1"].includes(hostname))
  } catch {
    return false
  }
}
