import { afterEach, describe, expect, it, vi } from "vitest"

import { DEFAULT_SEARCH } from "./config"
import {
  loadAllLookupItems,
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
    expect(urls.map(url => new URL(url).searchParams.get("page_size"))).toEqual(
      ["1000", "1000"]
    )
  })

  it("respects the key limit and keeps all CSV pages in order", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        response(
          {
            detail: {
              code: "PAGE_SIZE_EXCEEDS_KEY_LIMIT",
              message: "too large",
              details: { limit: 100 },
            },
          },
          false
        )
      )
      .mockResolvedValueOnce(response(lookupPayload(1, 4)))
      .mockResolvedValueOnce(response(lookupPayload(2, 4)))
      .mockResolvedValueOnce(response(lookupPayload(3, 4)))
      .mockResolvedValueOnce(response(lookupPayload(4, 4)))
    const items = await loadAllLookupItems({
      ...DEFAULT_SEARCH,
      q: "AAPL",
      p: 3,
    })
    expect(items.map(item => item.instrument_id)).toEqual([
      "instrument-1",
      "instrument-2",
      "instrument-3",
      "instrument-4",
    ])
    expect(
      fetchMock.mock.calls.map(([url]) => {
        const params = new URL(String(url)).searchParams
        return [params.get("page"), params.get("page_size"), params.get("q")]
      })
    ).toEqual([
      ["1", "1000", "AAPL"],
      ["1", "100", "AAPL"],
      ["2", "100", "AAPL"],
      ["3", "100", "AAPL"],
      ["4", "100", "AAPL"],
    ])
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
