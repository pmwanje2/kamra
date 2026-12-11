// Amounts are expressed in the period's property currency.
export type PeriodId = "day" | "mtd" | "ytd"
export type PeriodStatus = "open" | "closed"

export interface RevenueBasisInfo {
  mode: string
  label: string
  vat_rate: number | null
}

export interface RoomSupplySummary {
  physical: number
  ooo: number
  oos: number
  sellable: number
  usali: number
  history_complete: boolean
}

export interface DeferralMovement {
  opening: number
  billed_ahead: number
  released: number
  closing: number
}

export interface RoomMetricsSummary {
  sold: number
  occupied: number
  occupancy_pct: number
  earned: number
  billed: number
  deferral: DeferralMovement
  day_use_rooms?: number
  day_use_revenue?: number
  adr: number
  revpar: number
}

export interface DepartmentRevenueRow {
  key: string
  name: string
  net: number
  tax: number
  gross: number
  children: DepartmentRevenueRow[]
}

export interface OutletTenderRow {
  mode: string
  class: string
  amount: number
  txns: number
}

export interface OutletSalesRow {
  outlet: string
  food: number
  non_alcoholic_beverage: number
  alcohol: number
  other: number
  unclassified: number
  bills: number
  covers: number
  average_check: number
  item_discount: number
  order_discount: number
  net: number
  tax: number
  gross: number
  tenders: OutletTenderRow[]
}

export interface AllowanceSummary {
  rooms: number
  fnb: number
  other: number
  unallocated: number
  prior_day_corrections: number
  closed_bill_credit_notes?: number
}

export interface CollectionSummary {
  front_desk: number
  outlets: number
  total: number
  opening_receipts: number
  transfers: Record<string, unknown>[]
}

export interface PeriodPayload {
  id: PeriodId
  from_date: string
  to_date: string
  status: PeriodStatus
  currency: string
  revenue_basis?: RevenueBasisInfo
  supply: RoomSupplySummary
  rooms: RoomMetricsSummary
  departments: DepartmentRevenueRow[]
  outlets: OutletSalesRow[]
  allowances: AllowanceSummary
  total_revenue: number
  trevpar: number
  collections: CollectionSummary
  projected: Record<string, unknown> | null
  warnings: string[]
}
