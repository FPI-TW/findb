import { afterEach, describe, expect, it, vi } from "vitest"

import { DEFAULT_SEARCH } from "./config"
import {
  loadAllLookupItems,
  loadDatasets,
  loadLookupPage,
  loadFuturesContracts,
  loadIndexes,
} from "./data"

afterEach(() => vi.restoreAllMocks())

function response(payload: unknown, ok = true) {
  return {
    ok,
    status: ok ? 200 : 503,
    json: vi.fn().mockResolvedValue(payload),
  } as unknown as Response
}

function lookupPayload(page = 1, totalPages = 1) {
  return {
    success: true,
    data: [
      {
        instrument_id: `instrument-${page}`,
        market: "TW",
        symbol: "2330",
        name: "台積電",
        asset_class: "equity",
        currency: "TWD",
        timezone: "Asia/Taipei",
        status: "active",
        listed_date: null,
        delisted_date: null,
        coverage: { eod: null },
      },
    ],
    pagination: {
      page,
      page_size: 50,
      total_records: totalPages,
      total_pages: totalPages,
    },
    facets: {
      markets: ["TW"],
      asset_classes: ["equity"],
      statuses: ["active"],
    },
  }
}

describe("lookup API client", () => {
  it("requests the canonical instruments endpoint with NFKC search", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValue(response(lookupPayload()))
    await loadLookupPage({
      ...DEFAULT_SEARCH,
      q: "２３３０",
      m: "TW",
      ac: "equity",
      sb: "eod_latest_close",
      sd: "desc",
    })

    const url = String(fetchMock.mock.calls[0]?.[0])
    expect(
      url.startsWith("http://localhost:8080/api/v1/serve/instruments?")
    ).toBe(true)
    expect(Object.fromEntries(new URL(url).searchParams)).toEqual({
      q: "2330",
      market: "TW",
      asset_class: "equity",
      status: "active",
      sort_by: "eod_latest_close",
      sort_dir: "desc",
      page: "1",
      page_size: "50",
    })
  })

  it("fetches CSV pages in chunks accepted by the API", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(response(lookupPayload(1, 2)))
      .mockResolvedValueOnce(response(lookupPayload(2, 2)))
    expect(await loadAllLookupItems(DEFAULT_SEARCH)).toHaveLength(2)
    const urls = fetchMock.mock.calls.map(([url]) => String(url))
    expect(urls.every(url => url.includes("page_size=100"))).toBe(true)
  })

  it("reads parameter lists without client-side credentials", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValue(response({ data: [] }))
    await loadIndexes()
    await loadFuturesContracts("TX", "2026-11-30")
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "http://localhost:8080/api/v1/serve/indexes",
      "http://localhost:8080/api/v1/serve/futures/contracts?product_code=TX&active_on=2026-11-30&page_size=100",
    ])
    for (const [, init] of fetchMock.mock.calls) {
      expect(init).not.toHaveProperty("headers.X-API-Key")
    }
  })

  it("leaves the legacy minute-bar datasets out of the dataset list", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      response({
        data: [
          { dataset_key: "tw_equity_eod", operation_id: "list_eod" },
          { dataset_key: "tw_equity_minute", operation_id: "list_minute_bars" },
          {
            dataset_key: "tw_equity_bar_1m",
            operation_id: "list_intraday_bars",
          },
        ],
      })
    )
    expect((await loadDatasets()).map(item => item.dataset_key)).toEqual([
      "tw_equity_eod",
      "tw_equity_bar_1m",
    ])
  })

  it("shows the Serve error code and message", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({
          detail: { code: "INVALID_SYMBOLS", message: "bad code" },
        }),
        { status: 422 }
      )
    )
    await expect(loadIndexes()).rejects.toThrow(
      "伺服器回傳 HTTP 422：INVALID_SYMBOLS bad code"
    )
  })

  it("rejects non-success and malformed list responses", async () => {
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(response({}, false))
      .mockResolvedValueOnce(response({ success: true, data: [] }))
    await expect(loadLookupPage(DEFAULT_SEARCH)).rejects.toThrow("HTTP 503")
    await expect(loadLookupPage(DEFAULT_SEARCH)).rejects.toThrow(
      "Lookup API 回應格式不正確"
    )
  })
})
