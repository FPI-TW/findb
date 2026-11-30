import { describe, expect, it } from "vitest"

import { apiExamples, recentRange } from "./examples"
import type { Instrument } from "./types"

const base: Instrument = {
  instrument_id: "0195b2c4-0000-7000-8000-000000000700",
  market: "HK",
  asset_class: "equity",
  symbol: "00700",
  name: "Tencent",
  currency: "HKD",
  timezone: null,
  status: "active",
  listed_date: null,
  delisted_date: null,
  coverage: {
    eod: {
      first_date: "2026-10-21",
      latest_date: "2026-11-27",
      latest_close: "1",
    },
    exchange_quotes: { first_date: "2026-11-20", latest_date: "2026-11-27" },
  },
}

describe("request examples", () => {
  it("keeps the recent range within what is stored", () => {
    expect(
      recentRange({ first_date: "2026-11-20", latest_date: "2026-11-27" })
    ).toEqual({ start_date: "2026-11-20", end_date: "2026-11-27" })
    expect(
      recentRange({ first_date: "2020-01-01", latest_date: "2026-03-31" })
    ).toEqual({ start_date: "2026-03-03", end_date: "2026-03-31" })
  })

  it("lists only the endpoints holding the instrument's data", () => {
    const examples = apiExamples(base)
    expect(examples.map(example => example.operationId)).toEqual([
      "resolve_instruments",
      "list_eod",
      "get_latest_eod",
      "list_exchange_quotes",
    ])
    expect(examples.at(-1)?.path).toBe(
      "/api/v1/serve/exchange-quotes?instruments=HK:00700&start_date=2026-11-20&end_date=2026-11-27"
    )
  })

  it("adds TW bias ratios and intraday requests with their key notes", () => {
    const examples = apiExamples({
      ...base,
      market: "TW",
      symbol: "2330",
      coverage: {
        eod: base.coverage.eod,
        intraday_bars: { first_date: "2023-01-03", latest_date: "2026-11-27" },
      },
    })
    const byId = Object.fromEntries(examples.map(e => [e.operationId, e]))
    expect(byId.list_bias_ratios?.path).toContain("windows=5,20,60")
    expect(byId.list_intraday_bars?.path).toBe(
      "/api/v1/serve/intraday/bars?instrument_id=0195b2c4-0000-7000-8000-000000000700&interval=1m&start_date=2026-11-27&end_date=2026-11-27"
    )
    expect(byId.list_intraday_bars?.note).toContain("API key")
    expect(byId.get_intraday_download_manifest?.path).toContain(
      "month=2026-11&kind=bars"
    )
    expect(byId.list_intraday_ticks).toBeUndefined()
  })
})
