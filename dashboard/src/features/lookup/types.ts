export type DatasetKey = "instruments" | "indexes" | "datasets"
export type SortDirection = "asc" | "desc"
export type LookupSortKey =
  | "market"
  | "symbol"
  | "name"
  | "asset_class"
  | "currency"
  | "status"
  | "eod_first_date"
  | "eod_latest_date"
  | "eod_latest_close"

export interface EodCoverage {
  first_date: string
  latest_date: string
  latest_close: string | number | null
}

export interface DateCoverage {
  first_date: string
  latest_date: string
}

export interface Instrument {
  instrument_id: string
  market: string
  asset_class: string
  symbol: string
  name: string | null
  currency: string | null
  timezone: string | null
  status: string
  listed_date: string | null
  delisted_date: string | null
  coverage: {
    eod: EodCoverage | null
    futures?: DateCoverage | null
    intraday_bars?: DateCoverage | null
    intraday_ticks?: DateCoverage | null
    exchange_quotes?: DateCoverage | null
    institutional_flows?: DateCoverage | null
  }
}

export type LookupItem = Instrument

export interface LookupPagination {
  page: number
  page_size: number
  total_records: number
  total_pages: number
}

export interface InstrumentFacets {
  markets: string[]
  asset_classes: string[]
  statuses: string[]
}

export interface InstrumentLookupResponse {
  success: boolean
  data: Instrument[]
  pagination: LookupPagination
  facets: InstrumentFacets
}

export type LookupResponse = InstrumentLookupResponse

export interface LookupSearch {
  ds: DatasetKey
  q: string
  m: string
  ac: string
  st: string
  sb: LookupSortKey
  sd: SortDirection
  ps: number
  p: number
  id: string
}

export type LookupColumnKey =
  LookupSortKey | "intraday_first_date" | "intraday_latest_date"

export interface LookupColumn {
  key: LookupColumnKey
  label: string
  type?: "text" | "number" | "date" | "status"
  /** False when the API cannot sort by this column. */
  sortable?: boolean
}

export interface IndexDefinition {
  code: string
  name_en: string
  name_zh: string | null
  series: string
  parent_code: string | null
  classification: {
    scheme: string
    code: string
    name_en: string
    name_zh: string | null
  } | null
  history_start: string | null
  observed_from: string | null
  latest_report_date: string | null
  constituent_count: number
}

export interface FuturesContract {
  contract_id: string
  contract_code: string
  contract_month: string
  contract_type: string
  first_trade_date: string | null
  last_trade_date: string | null
}

export interface ServeDataset {
  dataset_key: string
  display_name: string
  market: string
  asset_class: string
  frequency: string
  data_kind: string
  interval: string
  operation_id: string
  volume_unit: string
  availability: "available" | "configured_empty"
  coverage: {
    coverage_start_date: string | null
    coverage_end_date: string | null
    instrument_count: number
  }
}
