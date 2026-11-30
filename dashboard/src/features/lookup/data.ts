import { resolvePublicApiUrl } from "./api-url"
import type {
  EodRow,
  ExchangeQuoteRow,
  FlowRow,
  FuturesContract,
  FuturesEodFilters,
  FuturesEodResponse,
  IndexDefinition,
  Instrument,
  InstrumentLookupResponse,
  IntradayBarRow,
  IntradayTickRow,
  LookupSearch,
} from "./types"

const INSTRUMENTS_ENDPOINT = "/api/v1/serve/instruments"

async function fetchJson<T>(url: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(resolvePublicApiUrl(url), {
    headers: { Accept: "application/json" },
    ...(signal ? { signal } : {}),
  })
  if (!response.ok) {
    throw new Error(
      `伺服器回傳 HTTP ${response.status}${await errorMessage(response)}`
    )
  }
  return (await response.json()) as T
}

/** The Serve error `code` and `message`, when the body carries them. */
async function errorMessage(response: Response) {
  try {
    const body = (await response.json()) as {
      detail?: { code?: unknown; message?: unknown }
    }
    const { code, message } = body.detail ?? {}
    if (typeof code === "string" && typeof message === "string")
      return `：${code} ${message}`
  } catch {
    // A body that is not JSON keeps the status-only message.
  }
  return ""
}

function lookupParams(
  search: LookupSearch,
  page = search.p,
  pageSize = search.ps
) {
  const params = new URLSearchParams({
    sort_by: search.sb,
    sort_dir: search.sd,
    page: String(page),
    page_size: String(pageSize),
  })
  const query = search.q.normalize("NFKC").trim()
  if (query) params.set("q", query)
  if (search.m !== "ALL") params.set("market", search.m)
  if (search.ac !== "ALL") params.set("asset_class", search.ac)
  if (search.st !== "ALL") params.set("status", search.st)
  return params
}

function assertLookupResponse(payload: InstrumentLookupResponse) {
  if (
    payload.success !== true ||
    !Array.isArray(payload.data) ||
    !payload.pagination ||
    !payload.facets
  ) {
    throw new Error("Lookup API 回應格式不正確")
  }
  return payload
}

export async function loadLookupPage(
  search: LookupSearch,
  signal?: AbortSignal
) {
  return assertLookupResponse(
    await fetchJson<InstrumentLookupResponse>(
      `${INSTRUMENTS_ENDPOINT}?${lookupParams(search)}`,
      signal
    )
  )
}

export async function loadAllLookupItems(
  search: LookupSearch,
  signal?: AbortSignal
) {
  const items: Instrument[] = []
  let page = 1
  let totalPages = 1
  do {
    const payload = assertLookupResponse(
      await fetchJson<InstrumentLookupResponse>(
        `${INSTRUMENTS_ENDPOINT}?${lookupParams(search, page, 100)}`,
        signal
      )
    )
    items.push(...payload.data)
    totalPages = Math.max(1, payload.pagination.total_pages)
    page += 1
  } while (page <= totalPages)
  return items
}

function readData<T>(payload: unknown): T[] {
  if (
    typeof payload !== "object" ||
    payload === null ||
    !("data" in payload) ||
    !Array.isArray(payload.data)
  ) {
    throw new Error("API 回應格式不正確")
  }
  return payload.data as T[]
}

export async function loadEod(id: string, signal?: AbortSignal) {
  return readData<EodRow>(
    await fetchJson(
      `/api/v1/serve/eod?instruments=${encodeURIComponent(id)}&page_size=10`,
      signal
    )
  )
}

export async function loadIntradayBars(id: string, signal?: AbortSignal) {
  return readData<IntradayBarRow>(
    await fetchJson(
      `/api/v1/serve/intraday/bars?instrument_id=${encodeURIComponent(id)}&page_size=10`,
      signal
    )
  )
}

export async function loadIntradayTicks(id: string, signal?: AbortSignal) {
  return readData<IntradayTickRow>(
    await fetchJson(
      `/api/v1/serve/intraday/ticks?instrument_id=${encodeURIComponent(id)}&page_size=10`,
      signal
    )
  )
}

export async function loadExchangeQuotes(id: string, signal?: AbortSignal) {
  return readData<ExchangeQuoteRow>(
    await fetchJson(
      `/api/v1/serve/exchange-quotes?instruments=${encodeURIComponent(id)}&page_size=5`,
      signal
    )
  )
}

export async function loadInstrumentFlows(id: string, signal?: AbortSignal) {
  return readData<FlowRow>(
    await fetchJson(
      `/api/v1/serve/institutional-flows?instruments=${encodeURIComponent(id)}&page_size=5`,
      signal
    )
  )
}

/** Flow rows of listed codes (warrants included), newest or oldest first. */
export async function loadFlowCodes(
  symbols: string,
  order: "asc" | "desc",
  pageSize: number,
  signal?: AbortSignal
) {
  const params = new URLSearchParams({
    symbols,
    order,
    page_size: String(pageSize),
  })
  return readData<FlowRow>(
    await fetchJson(`/api/v1/serve/institutional-flows?${params}`, signal)
  )
}

export async function loadIndexes(signal?: AbortSignal) {
  return readData<IndexDefinition>(
    await fetchJson("/api/v1/serve/indexes", signal)
  )
}

/** Contracts of one product quoted on or around `activeOn`. */
export async function loadFuturesContracts(
  productCode: string,
  activeOn: string,
  signal?: AbortSignal
) {
  const params = new URLSearchParams({
    product_code: productCode,
    active_on: activeOn,
    page_size: "100",
  })
  return readData<FuturesContract>(
    await fetchJson(`/api/v1/serve/futures/contracts?${params}`, signal)
  )
}

export async function loadFuturesEod(
  filters: FuturesEodFilters,
  signal?: AbortSignal
): Promise<FuturesEodResponse> {
  const params = new URLSearchParams({
    product_code: filters.productCode,
    page_size: "20",
  })
  if (filters.contractCode.trim())
    params.set("contract_code", filters.contractCode.trim().toUpperCase())
  if (filters.startDate) params.set("start_date", filters.startDate)
  if (filters.endDate) params.set("end_date", filters.endDate)
  if (filters.session) params.set("session", filters.session)
  if (filters.cursor) params.set("cursor", filters.cursor)
  const payload = await fetchJson<FuturesEodResponse>(
    `/api/v1/serve/futures/eod?${params}`,
    signal
  )
  if (
    payload.success !== true ||
    !Array.isArray(payload.data) ||
    !payload.pagination ||
    typeof payload.pagination.page_size !== "number" ||
    !(
      payload.pagination.next_cursor === null ||
      typeof payload.pagination.next_cursor === "string"
    )
  ) {
    throw new Error("期貨 EOD API 回應格式不正確")
  }
  return payload
}
