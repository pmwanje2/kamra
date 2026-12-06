import { call } from "./api"

export type SocialLogin = { name: string; provider_name: string }

export type SiteInfo = {
  login_policy_error?: boolean
  central_login?: boolean
  idp_logout_url?: string | null
  social_logins?: SocialLogin[]
  demo_mode: boolean
  version?: string
  app?: string
  site?: string
  channel?: string | null
  build?: string | null
  /** The hotel's or partner's own name and logo (Website / Navbar Settings). */
  brand_name?: string | null
  brand_logo?: string | null
  frappe_version?: string
}

let cached: Promise<SiteInfo> | null = null

export function getSiteInfo(fresh = false): Promise<SiteInfo> {
  if (fresh || !cached) {
    cached = call<SiteInfo>("kamra.public_api.site_info").catch(() => ({
      login_policy_error: true,
      demo_mode: false,
    }))
  }
  return cached
}

/** "2.6.17", "2.6.17 · nightly", "2.6.17 · nightly · 8f32098" */
export function versionLabel(info: SiteInfo | null): string | null {
  if (!info?.version) return null
  return [info.version, info.channel, info.build].filter(Boolean).join(" · ")
}
