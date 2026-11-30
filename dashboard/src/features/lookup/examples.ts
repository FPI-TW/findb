import type { DateCoverage, Instrument } from "./types"
import { apiSymbol } from "./utils"

export interface ApiExample {
  /** Stable key, also the Serve `operation_id`. */
  operationId: string
  title: string
  /** Path and query under the API host, e.g. `/api/v1/serve/eod?…`. */
  path: string
  /** Extra requirement of the endpoint, such as a key scope. */
  note?: string
}

const SERVE = "/api/v1/serve"
const INTRADAY_KEY_NOTE = "一律需要 API key。"

function request(path: string, params: Record<string, string>) {
  const query = new URLSearchParams(params).toString()
  // Keep `:` and `,` readable; both are valid in a query string.
  const readable = query.replaceAll("%3A", ":").replaceAll("%2C", ",")
  return `${SERVE}${path}${readable ? `?${readable}` : ""}`
}

/** The last month of a stored range: `latest` minus one month, not before `first`. */
export function recentRange(range: DateCoverage) {
  const latest = new Date(`${range.latest_date}T00:00:00Z`)
  const monthBack = new Date(latest)
  monthBack.setUTCMonth(monthBack.getUTCMonth() - 1)
  const start = monthBack.toISOString().slice(0, 10)
  return {
    start_date: start < range.first_date ? range.first_date : start,
    end_date: range.latest_date,
  }
}

/**
 * Example requests of every Serve endpoint holding data for the instrument,
 * dated within what is stored.
 */
export function apiExamples(item: Instrument, contractCode = ""): ApiExample[] {
  const { coverage } = item
  const selector = apiSymbol(item)
  const examples: ApiExample[] = [
    {
      operationId: "resolve_instruments",
      title: "以代號取得標的與資料範圍",
      path: request("/instruments/resolve", { symbols: selector }),
    },
  ]
  if (coverage.eod && item.asset_class !== "future") {
    examples.push(
      {
        operationId: "list_eod",
        title: "日 K",
        path: request("/eod", {
          instruments: selector,
          ...recentRange(coverage.eod),
        }),
      },
      {
        operationId: "get_latest_eod",
        title: "最新一筆日 K",
        path: request("/eod/latest", { instruments: selector }),
      }
    )
    if (item.market === "TW") {
      examples.push({
        operationId: "list_bias_ratios",
        title: "乖離率",
        path: request("/eod/bias-ratios", {
          instruments: selector,
          windows: "5,20,60",
          ...recentRange(coverage.eod),
        }),
      })
    }
  }
  if (coverage.futures) {
    examples.push(
      {
        operationId: "list_futures_contracts",
        title: "最新交易日有行情的合約",
        path: request("/futures/contracts", {
          product_code: item.symbol,
          active_on: coverage.futures.latest_date,
        }),
      },
      {
        operationId: "list_futures_eod",
        title: contractCode
          ? `期貨合約行情（${contractCode}）`
          : "期貨合約行情",
        path: request("/futures/eod", {
          product_code: item.symbol,
          ...(contractCode ? { contract_code: contractCode } : {}),
          ...recentRange(coverage.futures),
        }),
      }
    )
  }
  if (coverage.intraday_bars) {
    examples.push({
      operationId: "list_intraday_bars",
      title: "盤中 K 線（最新交易日）",
      path: request("/intraday/bars", {
        instrument_id: item.instrument_id,
        interval: "1m",
        start_date: coverage.intraday_bars.latest_date,
        end_date: coverage.intraday_bars.latest_date,
      }),
      note: `${INTRADAY_KEY_NOTE}1m 一次最多 31 天。`,
    })
  }
  if (coverage.intraday_ticks) {
    examples.push({
      operationId: "list_intraday_ticks",
      title: "逐筆成交（最新交易日）",
      path: request("/intraday/ticks", {
        instrument_id: item.instrument_id,
        trade_date: coverage.intraday_ticks.latest_date,
      }),
      note: INTRADAY_KEY_NOTE,
    })
  }
  const intraday = coverage.intraday_bars ?? coverage.intraday_ticks
  if (intraday) {
    examples.push({
      operationId: "get_intraday_download_manifest",
      title: "盤中 Parquet 下載連結（最新月份）",
      path: request("/intraday/downloads", {
        instrument_id: item.instrument_id,
        month: intraday.latest_date.slice(0, 7),
        kind: coverage.intraday_bars ? "bars" : "ticks",
      }),
      note: "需要同時有 serve 與 intraday_download scope 的 API key。",
    })
  }
  if (coverage.exchange_quotes) {
    examples.push({
      operationId: "list_exchange_quotes",
      title: "交易所官方行情",
      path: request("/exchange-quotes", {
        instruments: selector,
        ...recentRange(coverage.exchange_quotes),
      }),
    })
  }
  if (coverage.institutional_flows) {
    examples.push({
      operationId: "list_institutional_flows",
      title: "三大法人買賣超",
      path: request("/institutional-flows", {
        instruments: selector,
        ...recentRange(coverage.institutional_flows),
      }),
    })
  }
  return examples
}
