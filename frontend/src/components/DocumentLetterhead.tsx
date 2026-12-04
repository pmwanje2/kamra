import { copyLegend } from "../lib/copyLegend"
import { useT } from "../lib/i18n"
import { Badge } from "./ui/badge"

export interface LetterheadProperty {
  name: string
  legal_name?: string | null
  address?: string
  logo_url?: string | null
  gstin?: string | null
  tax_id_label?: string
  phone?: string | null
  email?: string | null
}

export function DocumentLegend({ revision, isVoid, isDraft }: {
  revision?: number | null; isVoid?: boolean; isDraft?: boolean
}) {
  const { t } = useT()
  const { label, state } = copyLegend(revision, { isVoid, isDraft })
  const tones = { error: "rose", neutral: "zinc", info: "sky", warning: "amber" } as const
  return <Badge tone={tones[state]}>{state === "warning" ? t("COPY {n}", { n: Number(revision) - 1 }) : t(label)}</Badge>
}

export function DocumentLetterhead({ property }: { property: LetterheadProperty }) {
  const { t } = useT()
  return <header className="flex min-w-0 items-start gap-3 break-inside-avoid">
    {property.logo_url && <img src={property.logo_url} alt="" onError={event => { event.currentTarget.style.display = "none" }} className="size-12 shrink-0 object-contain" />}
    <div className="min-w-0 break-words text-sm text-muted-ink">
      <h2 className="text-xl font-semibold text-ink">{property.legal_name || property.name}</h2>
      {property.legal_name && property.name !== property.legal_name && <p>{property.name}</p>}
      <p className="whitespace-pre-line">{property.address}</p>
      {property.gstin && <p>{t(property.tax_id_label || "Tax ID")}: {property.gstin}</p>}
      <p>{[property.phone, property.email].filter(Boolean).join(" · ")}</p>
    </div>
  </header>
}
