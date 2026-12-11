import { useEffect, useState } from "react"
import { call, type GuestHit, type GuestAlert } from "../../lib/api"
import { useT } from "../../lib/i18n"
import { choices, type Options, type Stay } from "../../lib/quickReservation"
import PhoneInput from "../PhoneInput"

export default function GuestQuickFields({
  stay,
  options,
  change,
  invalid,
}: {
  stay: Stay
  options: Options | null
  change: (patch: Partial<Stay>) => void
  invalid: boolean
}) {
  const { t } = useT()
  const [hits, setHits] = useState<(GuestHit & { salutation?: string })[]>([])
  const [alert, setAlert] = useState<GuestAlert | null>(null)
  useEffect(() => {
    let live = true
    setHits([])
    const timer = setTimeout(() => {
      if (!stay.guest && stay.guest_name.trim().length >= 2)
        call<typeof hits>("kamra.api.guest_search", { q: stay.guest_name })
          .then((rows) => {
            if (live) setHits(rows ?? [])
          })
          .catch(() => {})
    }, 250)
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [stay.guest, stay.guest_name])
  useEffect(() => {
    let live = true
    setAlert(null)
    if (stay.guest || stay.phone)
      call<GuestAlert>("kamra.api.guest_alert", {
        guest: stay.guest || undefined,
        phone: stay.phone || undefined,
      })
        .then((a) => {
          if (live) setAlert(a)
        })
        .catch(() => {})
    return () => {
      live = false
    }
  }, [stay.guest, stay.phone])
  const salutations = choices(options?.salutations)
  const showSalutation = salutations.length > 0 || Boolean(stay.salutation)
  return (
    <section className="quick-grid">
      {showSalutation && (
        <label>
          {t("Salutation")}
          <select
            aria-label={t("Salutation")}
            value={stay.salutation}
            onChange={(e) => change({ salutation: e.target.value })}
          >
            <option />
            {salutations.map((s) => (
              <option key={s.value} value={s.value}>
                {t(s.label)}
              </option>
            ))}
          </select>
        </label>
      )}
      <div>
        <label>
          {t("Guest name")}
          <input
            id="booking-guest"
            autoComplete="off"
            value={stay.guest_name}
            aria-invalid={invalid && !stay.guest_name.trim()}
            onChange={(e) =>
              change({
                guest_name: e.target.value,
                guest: "",
                vip: false,
                ...(stay.guest ? { email: "" } : {}),
              })
            }
          />
        </label>
        {hits.map((h) => (
          <button
            key={h.name}
            onClick={() =>
              change({
                guest: h.name,
                guest_name: h.full_name,
                phone: h.phone || "",
                email: h.email || "",
                salutation: h.salutation || "",
                vip: !!h.vip,
              })
            }
          >
            {h.full_name} {h.phone}
          </button>
        ))}
        {stay.vip && <span>{t("VIP")}</span>}
      </div>
      <div>
        <label htmlFor="booking-phone">{t("Mobile")}</label>
        <PhoneInput
          id="booking-phone"
          value={stay.phone}
          country={options?.property?.country}
          onChange={(phone) => change({ phone })}
        />
      </div>

      {!!alert?.blacklisted && (
        <p role="alert">
          {t("Blacklisted guest")} {alert.blacklist_reason}
        </p>
      )}
    </section>
  )
}
