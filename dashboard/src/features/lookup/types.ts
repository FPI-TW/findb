export type DatasetKey = "instruments" | "indexes" | "flows"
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

export interface EodRow {
  trade_date: string
  close: string | number | null
  volume: string | number | null
}

export interface IntradayBarRow {
  trade_date: string
  bar_start_time: string
  close: string | number
  volume: string | number | null
}

export interface IntradayTickRow {
  trade_date: string
  trade_time: string
  sequence: number
  price: string | number
  volume: string | number
}

export interface ExchangeQuoteRow {
  trade_date: string
  close: string | number | null
  bid: string | number | null
  ask: string | number | null
  trading_status: string
}

export interface FlowRow {
  trade_date: string
  board: string
  symbol: string
  name: string | null
  instrument: { instrument_id: string; market: string; symbol: string } | null
  total_net: number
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

export type FuturesSession = "regular" | "after_hours"

export interface FuturesEodRow {
  contract_id: string
  instrument_id: string
  product_code: string
  contract_code: string
  contract_month: string
  trade_date: string
  session: FuturesSession
  open: string | number | null
  high: string | number | null
  low: string | number | null
  close: string | number | null
  volume: string | number | null
  settlement_price: string | number | null
  open_interest: string | number | null
  source: string
  source_fetched_at: string | null
  asof_ts: string | null
}

export interface FuturesEodFilters {
  productCode: string
  contractCode: string
  startDate: string
  endDate: string
  session: FuturesSession | ""
  cursor: string
}

export interface FuturesEodResponse {
  success: true
  data: FuturesEodRow[]
  pagination: { page_size: number; next_cursor: string | null }
}
