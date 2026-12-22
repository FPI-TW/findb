import { resolvePublicApiUrl } from "./api-url"
import type {
  FuturesContract,
  IndexDefinition,
  ServeDataset,
  InstrumentLookupResponse,
  LookupSearch,
} from "./types"

const INSTRUMENTS_ENDPOINT = "/api/v1/serve/instruments"

class PageSizeError extends Error {
  constructor(
    readonly limit: number,
    message: string
  ) {
    super(message)
  }
}

async function fetchJson<T>(url: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(resolvePublicApiUrl(url), {
    headers: { Accept: "application/json" },
    ...(signal ? { signal } : {}),
  })
  if (!response.ok) {
    const detail = await errorDetail(response)
    const message = `伺服器回傳 HTTP ${response.status}${detail?.message ?? ""}`
    if (detail?.limit) throw new PageSizeError(detail.limit, message)
    throw new Error(message)
  }
  return (await response.json()) as T
}

async function errorDetail(response: Response) {
  try {
    const body = (await response.json()) as {
      detail?: {
        code?: unknown
        message?: unknown
        details?: { limit?: unknown }
      }
    }
    const { code, message, details } = body.detail ?? {}
    if (typeof code === "string" && typeof message === "string") {
      const limit = details?.limit
      return {
        message: `：${code} ${message}`,
        limit:
          code === "PAGE_SIZE_EXCEEDS_KEY_LIMIT" &&
          typeof limit === "number" &&
          Number.isSafeInteger(limit) &&
          limit > 0
            ? limit
            : undefined,
      }
    }
  } catch {
    // A body that is not JSON keeps the status-only message.
  }
  return undefined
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
  let size = 1000
  const readPage = async (page: number) =>
    assertLookupResponse(
      await fetchJson<InstrumentLookupResponse>(
        `${INSTRUMENTS_ENDPOINT}?${lookupParams(search, page, size)}`,
        signal
      )
    )

  let first: InstrumentLookupResponse
  try {
    first = await readPage(1)
  } catch (error) {
    // Older deployments and smaller keys advertise their own cap.
    if (!(error instanceof PageSizeError) || error.limit >= size) throw error
    size = error.limit
    first = await readPage(1)
  }
  const items = [...first.data]
  const pages = first.pagination.total_pages
  // Keep request concurrency bounded and append in the server's sort order.
  for (let page = 2; page <= pages; page += 2) {
    const pending = [readPage(page)]
    if (page < pages) pending.push(readPage(page + 1))
    for (const batch of await Promise.all(pending)) items.push(...batch.data)
  }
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

export async function loadDatasets(signal?: AbortSignal) {
  return readData<ServeDataset>(
    await fetchJson("/api/v1/serve/datasets", signal)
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
