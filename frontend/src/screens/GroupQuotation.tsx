import { useEffect, useState } from "react"
import { ArrowLeft, Printer } from "lucide-react"
import { Link, useParams } from "react-router-dom"
import { call } from "../lib/api"
import { Button } from "../components/ui/button"
import { cur, fmtAmount } from "../lib/money"
import { serverError } from "../lib/resource"
import { printWithOrientation } from "../lib/print"
import { t as translate, useUILanguage } from "../lib/i18n"

/** Printable group quotation / proforma - what the group's rooms cost per
 *  type and night, the deposit asked, and the terms - to send the client
 *  before they confirm. Nothing is posted. */

interface PriceRow {
  room_type: string
  room_type_name: string
  rooms: number
  nightly: Record<string, number>
  room_nights: number
  group_rate: boolean
  cleaning_fee_per_room: number
  sold_rate: number
  before_tax: number
  tax: number
  levy: number
  total: number
}
interface Quote {
  property: {
    property_name: string
    logo_url: string | null
    address: string
    phone: string | null
    email: string | null
    website: string | null
    tax_id: string | null
    tax_id_label: string
    tax_label: string
  }
  group: {
    name: string
    group_name: string
    group_type: string | null
    status: string
    company: string | null
    contact: string | null
    master_pays: string | null
    check_in_date: string
    check_out_date: string
    cutoff_date: string
    attrition_pct: number
    deposit_due: number
  }
  prices: { cleaning_fee: number; cleaning_tax: number; rates_include_tax?: number; room_levy_inclusive?: number; sold_subtotal: number; rounding?: number; room_tax: number; levy_tax: number; rows: PriceRow[]; nights: number; before_tax: number; tax: number; levy: number; total: number }
  issued_on: string
}

const money = (n: number) =>
  `${cur()}${fmtAmount(n)}`

export default function GroupQuotation() {
  useUILanguage()
  const { name } = useParams()
  const [d, setD] = useState<Quote | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (name)
      call<Quote>("kamra.api.group_quotation", { group_booking: name })
        .then(setD)
        .catch((e) => setError(serverError(e)))
  }, [name])

  if (error) return <p className="py-10 text-center text-danger-text">{error}</p>
  if (!d) return <p className="py-10 text-center text-muted-ink">{translate("Loading…")}</p>

  const { property: p, group: g, prices } = d
  const inclusive = Boolean(prices.rates_include_tax || prices.room_levy_inclusive)
  return (
    <div className="mx-auto max-w-3xl">
      <div className="mb-4 flex items-center justify-between print:hidden">
        <Link
          to={`/groups?open=${encodeURIComponent(g.name)}`}
          className="inline-flex items-center gap-1.5 text-sm text-muted-ink hover:text-ink"
        >
          <ArrowLeft className="size-4" aria-hidden />{translate("Back to the group")}
        </Link>
        <Button onClick={() => printWithOrientation({ reportKey: "group-quotation", width: "narrow" })}>
          <Printer className="size-4" aria-hidden />{translate("Print / Save as PDF")}
        </Button>
      </div>

      <div className="space-y-6 rounded-xl border border-line bg-surface p-8 text-sm print:border-0 print:p-0">
        <header className="flex items-start justify-between gap-6">
          <div>
            {p.logo_url && <img src={p.logo_url} alt="" className="mb-2 h-12 object-contain" />}
            <div className="text-lg font-semibold text-ink">{p.property_name}</div>
            <div className="text-muted-ink">{p.address}</div>
            <div className="text-muted-ink">{[p.phone, p.email, p.website].filter(Boolean).join(" · ")}</div>
            {p.tax_id && <div className="text-muted-ink">{translate(p.tax_id_label)}: {p.tax_id}</div>}
          </div>
          <div className="text-right">
            <div className="text-xl font-semibold tracking-tight text-ink">
              {g.status === "Open" ? translate("Group quotation") : translate("Group proforma")}
            </div>
            <div className="text-muted-ink">{g.name}</div>
            <div className="text-muted-ink">{translate("Issued {v0}", { v0: d.issued_on })}</div>
          </div>
        </header>

        <section className="grid gap-1 rounded-lg bg-canvas p-4 sm:grid-cols-2">
          <div><span className="text-muted-ink">{translate("Group")}: </span>{g.group_name}{g.group_type ? ` (${translate(g.group_type)})` : ""}</div>
          {g.company && <div><span className="text-muted-ink">{translate("Company")}: </span>{g.company}</div>}
          {g.contact && <div><span className="text-muted-ink">{translate("Contact")}: </span>{g.contact}</div>}
          <div>
            <span className="text-muted-ink">{translate("Stay")}: </span>
            {g.check_in_date} → {g.check_out_date} · {translate("{v0} night(s)", { v0: String(prices.nights) })}
          </div>
        </section>

        <table className="w-full">
          <thead>
            <tr className="border-b border-line text-left text-xs text-muted-ink">
              <th className="py-2 pr-2 font-medium">{translate("Room type")}</th>
              <th className="py-2 pr-2 text-right font-medium">{translate("Rooms")}</th>
              <th className="py-2 pr-2 text-right font-medium">{translate("Room-nights")}</th>
              <th className="py-2 pr-2 text-right font-medium">{translate("Rate / night")}</th>
              <th className="py-2 pr-2 text-right font-medium">{translate(p.tax_label)}</th>
              <th className="py-2 text-right font-medium">{translate("Amount")}</th>
            </tr>
          </thead>
          <tbody>
            {prices.rows.map((r) => (
              <tr key={r.room_type} className="border-b border-line-subtle align-top">
                <td className="py-2 pr-2">
                  {r.room_type_name}
                  {r.group_rate && <span className="ml-1 text-xs text-accent-ink">{translate("group rate")}</span>}
                  {r.cleaning_fee_per_room > 0 && (
                    <div className="text-xs text-muted-ink">{translate("Cleaning fee per room")} · {money(r.cleaning_fee_per_room)}</div>
                  )}
                  {Object.keys(r.nightly).length > 0 && (
                    <div className="text-xs text-muted-ink">
                      {Object.entries(r.nightly).map(([date, n]) => `${date.slice(5)}: ${n}`).join(" · ")}
                    </div>
                  )}
                </td>
                <td className="py-2 pr-2 text-right">{r.rooms}</td>
                <td className="py-2 pr-2 text-right">{r.room_nights}</td>
                <td className="py-2 pr-2 text-right">{money(r.sold_rate)}</td>
                <td className="py-2 pr-2 text-right">{money(r.tax)}</td>
                <td className="py-2 text-right font-medium">{money(r.total)}</td>
              </tr>
            ))}
          </tbody>
          <tfoot>
            <tr><td colSpan={5} className="pt-3 text-right text-muted-ink">{translate(inclusive ? "Room subtotal" : "Rooms before tax")}</td><td className="pt-3 text-right">{money(prices.sold_subtotal)}</td></tr>
            <tr><td colSpan={5} className="text-right text-muted-ink">{translate(p.tax_label)}{Boolean(prices.rates_include_tax) && <> ({translate("included")})</>}</td><td className="text-right">{money(prices.room_tax)}</td></tr>
            {prices.cleaning_fee > 0 && (
              <tr><td colSpan={5} className="text-end text-muted-ink">{translate("Cleaning fee")}</td>
                <td className="text-end">{money(prices.cleaning_fee + (prices.rates_include_tax ? prices.cleaning_tax : 0))}</td></tr>
            )}
            {prices.cleaning_tax > 0 && (
              <tr><td colSpan={5} className="text-end text-muted-ink">
                {translate("{tax} on cleaning fee", { tax: translate(p.tax_label) })}
                {Boolean(prices.rates_include_tax) && <> ({translate("included")})</>}
              </td><td className="text-end">{money(prices.cleaning_tax)}</td></tr>
            )}
            {prices.levy > 0 && (
              <tr><td colSpan={5} className="text-right text-muted-ink">{translate("Room levy")}{Boolean(prices.room_levy_inclusive) && <> ({translate("included")})</>}</td><td className="text-right">{money(prices.levy)}</td></tr>
            )}
            {prices.levy_tax > 0 && (
              <tr><td colSpan={5} className="text-end text-muted-ink">
                {translate("{tax} on room levy", { tax: translate(p.tax_label) })}
                {Boolean(prices.rates_include_tax && prices.room_levy_inclusive) && <> ({translate("included")})</>}
              </td><td className="text-end">{money(prices.levy_tax)}</td></tr>
            )}
            {Boolean(prices.rounding) && (
              <tr><td colSpan={5} className="text-end text-muted-ink">{translate("Rounding")}</td>
                <td className="text-end">{money(prices.rounding ?? 0)}</td></tr>
            )}
            <tr className="text-base font-semibold"><td colSpan={5} className="pt-1 text-right">{translate("Total")}</td><td className="pt-1 text-right">{money(prices.total)}</td></tr>
            {g.deposit_due > 0 && (
              <tr><td colSpan={5} className="pt-2 text-right text-secondary-ink">{translate("Deposit to confirm")}</td><td className="pt-2 text-right font-medium">{money(g.deposit_due)}</td></tr>
            )}
          </tfoot>
        </table>

        <section className="space-y-1 text-secondary-ink">
          <div className="font-medium text-ink">{translate("Terms")}</div>
          <ul className="list-disc space-y-1 pl-5">
            <li>{translate("Rooms are held until {v0}. Rooms not named by then are released.", { v0: g.cutoff_date })}</li>
            {g.attrition_pct > 0 && (
              <li>{translate("Up to {v0}% of the room-nights can be released without charge; room-nights released beyond that are charged.", { v0: String(g.attrition_pct) })}</li>
            )}
            {g.master_pays && <li>{translate("The main room pays: {v0}. Each guest pays their own extras.", { v0: translate(g.master_pays) })}</li>}
            <li>{translate("Room prices exclude meals and extras unless stated. Tax as applicable on the day of stay.")}</li>
          </ul>
        </section>
      </div>
    </div>
  )
}
