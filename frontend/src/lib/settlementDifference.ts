import { call } from "./api"

export type SettlementDifference = {
  folio: string
  modified: string
  residual: number
  tolerance: number
  transaction_code: string | null
  reason_if_not_clearable?: string | null
} & (
  | { kind: "fx"; clearable: true; foreign_currency: string; foreign_charges: number; foreign_payments: number }
  | { kind: "fx" | "payment" | "none"; clearable: false; foreign_currency: string | null; foreign_charges: number | null; foreign_payments: number | null }
  | { kind: "payment"; clearable: true; foreign_currency: string | null; foreign_charges: number | null; foreign_payments: number | null }
)

export function clearSettlementDifference(difference: SettlementDifference, key: string) {
  return call("kamra.api.clear_settlement_difference", {
    folio: difference.folio, idempotency_key: key, expected_modified: difference.modified,
  })
}
