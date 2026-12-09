import { call } from "./api"

export type SettlementDifference = {
  folio: string
  modified: string
  residual: number
  tolerance: number
  transaction_code: string | null
  clearable: boolean
} & (
  | { kind: "fx"; foreign_currency: string; foreign_charges: number; foreign_payments: number }
  | { kind: "payment" | "none"; foreign_currency: string | null; foreign_charges: number | null; foreign_payments: number | null }
)

export function clearSettlementDifference(difference: SettlementDifference, key: string) {
  return call("kamra.api.clear_settlement_difference", {
    folio: difference.folio, idempotency_key: key, expected_modified: difference.modified,
  })
}
