import "@testing-library/jest-dom/vitest"

import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const mocks = vi.hoisted(() => ({
  loadEod: vi.fn(),
  loadIntradayBars: vi.fn(),
  loadIntradayTicks: vi.fn(),
  loadExchangeQuotes: vi.fn(),
  loadInstrumentFlows: vi.fn(),
  loadFuturesEod: vi.fn(),
  loadFuturesContracts: vi.fn(),
}))
vi.mock("./data", () => mocks)

import { chooseSelectOption } from "../../test-utils/select"
import { DetailDrawer } from "./DetailDrawer"
import type { Instrument } from "./types"

const instrument: Instrument = {
  instrument_id: "instrument-1",
  market: "TW",
  asset_class: "equity",
  symbol: "2330",
  name: "台積電",
  currency: "TWD",
  timezone: "Asia/Taipei",
  status: "active",
  listed_date: "1994-09-05",
  delisted_date: null,
  coverage: {
    eod: {
      first_date: "1994-09-05",
      latest_date: "2026-07-22",
      latest_close: "1085.5",
    },
    intraday_bars: { first_date: "2023-01-03", latest_date: "2026-07-22" },
    intraday_ticks: { first_date: "2023-01-03", latest_date: "2026-07-22" },
    exchange_quotes: null,
    institutional_flows: {
      first_date: "2026-01-02",
      latest_date: "2026-07-22",
    },
  },
}

function renderDrawer(item = instrument, onClose = vi.fn()) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  })
  const view = render(
    <QueryClientProvider client={queryClient}>
      <DetailDrawer item={item} onClose={onClose} onCopied={vi.fn()} />
    </QueryClientProvider>
  )
  return { ...view, onClose }
}

beforeEach(() => {
  mocks.loadFuturesEod.mockReset().mockResolvedValue({
    success: true,
    data: [
      {
        contract_id: "contract-1",
        instrument_id: "instrument-2",
        product_code: "TX",
        contract_code: "TX:202610",
        contract_month: "202610",
        trade_date: "2026-10-01",
        session: "regular",
        open: "100",
        high: "110",
        low: "90",
        close: "105",
        volume: 1000,
        settlement_price: null,
        open_interest: null,
        source: "taifex",
        source_fetched_at: null,
        asof_ts: null,
      },
      {
        contract_id: "contract-1",
        instrument_id: "instrument-2",
        product_code: "TX",
        contract_code: "TX:202610",
        contract_month: "202610",
        trade_date: "2026-10-01",
        session: "after_hours",
        open: "106",
        high: "112",
        low: "101",
        close: "110",
        volume: 800,
        settlement_price: null,
        open_interest: null,
        source: "taifex",
        source_fetched_at: null,
        asof_ts: null,
      },
    ],
    pagination: { page_size: 20, next_cursor: "next" },
  })
  mocks.loadEod
    .mockReset()
    .mockResolvedValue([
      { trade_date: "2026-07-22", close: "1085.5", volume: 1234 },
    ])
  mocks.loadIntradayBars.mockReset().mockResolvedValue([
    {
      trade_date: "2026-07-22",
      bar_start_time: "2026-07-22T09:01:00+08:00",
      close: "1086",
      volume: 12,
    },
  ])
  mocks.loadIntradayTicks.mockReset().mockResolvedValue([
    {
      trade_date: "2026-07-22",
      trade_time: "09:00:00.123456",
      sequence: 1,
      price: "1084",
      volume: 3,
    },
  ])
  mocks.loadExchangeQuotes.mockReset().mockResolvedValue([])
  mocks.loadInstrumentFlows.mockReset().mockResolvedValue([
    {
      trade_date: "2026-07-22",
      board: "TWSE",
      symbol: "2330",
      name: "台積電",
      instrument: null,
      total_net: 123456,
    },
  ])
  mocks.loadFuturesContracts.mockReset().mockResolvedValue([
    {
      contract_id: "contract-1",
      contract_code: "TX:202612",
      contract_month: "202612",
      contract_type: "monthly",
      first_trade_date: "2025-12-18",
      last_trade_date: "2026-11-30",
    },
  ])
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe("DetailDrawer", () => {
  it("uses futures endpoint and keeps day and night contracts separate with null values", async () => {
    renderDrawer({
      ...instrument,
      instrument_id: "instrument-2",
      asset_class: "future",
      symbol: "TX",
      coverage: {
        eod: {
          first_date: "2026-10-01",
          latest_date: "2026-10-01",
          latest_close: null,
        },
        futures: { first_date: "2026-10-01", latest_date: "2026-10-01" },
      },
    })
    expect(await screen.findAllByText("TX:202610")).toHaveLength(2)
    expect(screen.getAllByText("日盤").length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText("夜盤").length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText("—").length).toBeGreaterThanOrEqual(4)
    expect(mocks.loadEod).not.toHaveBeenCalled()
    expect(mocks.loadIntradayBars).not.toHaveBeenCalled()
    expect(mocks.loadFuturesContracts).toHaveBeenCalledWith(
      "TX",
      expect.stringMatching(/^\d{4}-\d{2}-\d{2}$/),
      expect.any(AbortSignal)
    )
    fireEvent.click(await screen.findByRole("button", { name: "TX:202612" }))
    await waitFor(() =>
      expect(mocks.loadFuturesEod).toHaveBeenLastCalledWith(
        expect.objectContaining({ contractCode: "TX:202612" }),
        expect.any(AbortSignal)
      )
    )
    chooseSelectOption(screen.getByLabelText("交易時段"), "夜盤")
    await waitFor(() =>
      expect(mocks.loadFuturesEod).toHaveBeenLastCalledWith(
        expect.objectContaining({ productCode: "TX", session: "after_hours" }),
        expect.any(AbortSignal)
      )
    )
    fireEvent.click(await screen.findByRole("button", { name: "下一頁" }))
    await waitFor(() =>
      expect(mocks.loadFuturesEod).toHaveBeenLastCalledWith(
        expect.objectContaining({ cursor: "next" }),
        expect.any(AbortSignal)
      )
    )
  })
  it("loads each endpoint's recent rows only when coverage exists", async () => {
    renderDrawer()
    expect(await screen.findByText("1085.5")).toBeInTheDocument()
    expect(
      await screen.findByText("2026-07-22T09:01:00+08:00")
    ).toBeInTheDocument()
    expect(await screen.findByText("09:00:00.123456")).toBeInTheDocument()
    expect(await screen.findByText("123,456")).toBeInTheDocument()
    for (const loader of [
      mocks.loadEod,
      mocks.loadIntradayBars,
      mocks.loadIntradayTicks,
      mocks.loadInstrumentFlows,
    ]) {
      expect(loader).toHaveBeenCalledWith(
        "instrument-1",
        expect.any(AbortSignal)
      )
    }
    expect(mocks.loadExchangeQuotes).not.toHaveBeenCalled()
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" })
  })

  it("lists the API selector and each endpoint's stored range", () => {
    renderDrawer()
    const coverage = within(
      screen.getByRole("region", { name: "API 資料範圍" })
    )
    expect(coverage.getByText("/eod")).toBeInTheDocument()
    expect(coverage.getByText("/intraday/bars")).toBeInTheDocument()
    expect(coverage.getByText("/institutional-flows")).toBeInTheDocument()
    expect(coverage.queryByText("/exchange-quotes")).not.toBeInTheDocument()
    expect(coverage.getByText("month：2023-01 ～ 2026-07")).toBeInTheDocument()
    expect(screen.getByText("TW:2330")).toBeInTheDocument()
  })

  it("shows unavailable and error states independently", async () => {
    mocks.loadEod.mockRejectedValue(new Error("EOD 服務失敗"))
    renderDrawer({
      ...instrument,
      coverage: {
        ...instrument.coverage,
        intraday_bars: null,
        intraday_ticks: null,
        institutional_flows: null,
      },
    })
    expect(await screen.findByText("EOD 服務失敗")).toBeInTheDocument()
    expect(screen.queryByText(/盤中 K 線/)).not.toBeInTheDocument()
    expect(mocks.loadIntradayBars).not.toHaveBeenCalled()
  })

  it("contains keyboard focus and restores the prior focus", async () => {
    const trigger = document.createElement("button")
    document.body.append(trigger)
    trigger.focus()
    const { onClose, unmount } = renderDrawer()
    const dialog = screen.getByRole("dialog")
    const drawer = within(dialog)
    const close = drawer.getByRole("button", { name: "關閉詳情" })
    const copyId = drawer.getByRole("button", { name: "複製 ID" })
    await waitFor(() => expect(dialog).toHaveFocus())

    fireEvent.keyDown(dialog, { key: "Tab", shiftKey: true })
    expect(copyId).toHaveFocus()
    fireEvent.keyDown(copyId, { key: "Tab" })
    expect(close).toHaveFocus()
    fireEvent.keyDown(close, { key: "Tab", shiftKey: true })
    expect(copyId).toHaveFocus()

    const hidden = document.createElement("button")
    hidden.hidden = true
    dialog.append(hidden)
    close.focus()
    fireEvent.keyDown(close, { key: "Tab", shiftKey: true })
    expect(copyId).toHaveFocus()

    const buttons = drawer.getAllByRole("button")
    for (const button of buttons) button.setAttribute("disabled", "")
    dialog.focus()
    fireEvent.keyDown(dialog, { key: "Tab" })
    expect(dialog).toHaveFocus()
    close.removeAttribute("disabled")
    fireEvent.keyDown(dialog, { key: "Tab", shiftKey: true })
    expect(close).toHaveFocus()
    fireEvent.keyDown(close, { key: "Tab" })
    expect(close).toHaveFocus()

    fireEvent.keyDown(close, { key: "Escape" })
    expect(onClose).toHaveBeenCalledOnce()
    unmount()
    expect(trigger).toHaveFocus()
    trigger.remove()
  })
})
