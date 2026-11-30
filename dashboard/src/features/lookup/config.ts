import type { LookupColumn, LookupSearch } from "./types"

export const PAGE_SIZES = [25, 50, 100] as const
export const LOOKUP_STORAGE_KEY = "findb.lookup.preferences.v4"

export const DEFAULT_SEARCH: LookupSearch = {
  ds: "instruments",
  q: "",
  m: "ALL",
  ac: "ALL",
  st: "active",
  sb: "market",
  sd: "asc",
  ps: 50,
  p: 1,
  id: "",
}

export const LOOKUP_COLUMNS: LookupColumn[] = [
  { key: "market", label: "Market" },
  { key: "symbol", label: "Symbol" },
  { key: "name", label: "Name" },
  { key: "asset_class", label: "Asset Class" },
  { key: "currency", label: "CCY" },
  { key: "eod_first_date", label: "EOD First", type: "date" },
  { key: "eod_latest_date", label: "EOD Latest", type: "date" },
  { key: "eod_latest_close", label: "EOD Close", type: "number" },
  {
    key: "intraday_first_date",
    label: "Intraday First",
    type: "date",
    sortable: false,
  },
  {
    key: "intraday_latest_date",
    label: "Intraday Latest",
    type: "date",
    sortable: false,
  },
  { key: "status", label: "Status", type: "status" },
]
