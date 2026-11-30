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
  loadFuturesContracts: vi.fn(),
}))
vi.mock("./data", () => mocks)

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

function renderDrawer(
  item = instrument,
  onClose = vi.fn(),
  onCopied = vi.fn()
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  })
  const view = render(
    <QueryClientProvider client={queryClient}>
      <DetailDrawer item={item} onClose={onClose} onCopied={onCopied} />
    </QueryClientProvider>
  )
  return { ...view, onClose }
}

const future: Instrument = {
  ...instrument,
  instrument_id: "instrument-2",
  asset_class: "future",
  symbol: "TX",
  name: "臺股期貨",
  coverage: {
    eod: null,
    futures: { first_date: "1998-07-21", latest_date: "2026-11-27" },
  },
}

beforeEach(() => {
  mocks.loadFuturesContracts.mockReset().mockResolvedValue([
    {
      contract_id: "contract-1",
      contract_code: "TX:202612",
      contract_month: "202612",
      contract_type: "monthly",
      first_trade_date: "2025-12-18",
      last_trade_date: "2026-11-27",
    },
  ])
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: vi.fn().mockResolvedValue(undefined) },
  })
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function examples() {
  return within(screen.getByRole("region", { name: /API 請求範例/ }))
}

describe("DetailDrawer", () => {
  it("shows request examples instead of loading the instrument's data", () => {
    renderDrawer()
    const list = examples()
    expect(
      list.getByText(
        "GET /api/v1/serve/eod?instruments=TW:2330&start_date=2026-06-22&end_date=2026-07-22"
      )
    ).toBeInTheDocument()
    expect(
      list.getByText(
        "GET /api/v1/serve/intraday/ticks?instrument_id=instrument-1&trade_date=2026-07-22"
      )
    ).toBeInTheDocument()
    expect(list.getByText("list_institutional_flows")).toBeInTheDocument()
    expect(list.queryByText("list_exchange_quotes")).not.toBeInTheDocument()
    expect(mocks.loadFuturesContracts).not.toHaveBeenCalled()
  })

  it("copies an example as a URL or a curl command", async () => {
    const onCopied = vi.fn()
    renderDrawer(instrument, vi.fn(), onCopied)
    fireEvent.click(screen.getByRole("button", { name: "複製 日 K curl" }))
    await waitFor(() => expect(onCopied).toHaveBeenCalledWith("curl已複製"))
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith(
      'curl -H "X-API-Key: $FINDB_API_KEY" "http://localhost:8080/api/v1/serve/eod?instruments=TW:2330&start_date=2026-06-22&end_date=2026-07-22"'
    )
  })

  it("puts a picked contract code into the futures example", async () => {
    renderDrawer(future)
    expect(mocks.loadFuturesContracts).toHaveBeenCalledWith(
      "TX",
      "2026-11-27",
      expect.any(AbortSignal)
    )
    expect(
      examples().getByText(
        "GET /api/v1/serve/futures/eod?product_code=TX&start_date=2026-10-27&end_date=2026-11-27"
      )
    ).toBeInTheDocument()
    fireEvent.click(await screen.findByRole("button", { name: "TX:202612" }))
    expect(
      examples().getByText(
        "GET /api/v1/serve/futures/eod?product_code=TX&contract_code=TX:202612&start_date=2026-10-27&end_date=2026-11-27"
      )
    ).toBeInTheDocument()
    expect(examples().queryByText("list_eod")).not.toBeInTheDocument()
  })

  it("lists the API selector and each endpoint's stored range", () => {
    renderDrawer()
    const coverage = within(
      screen.getByRole("region", { name: "API 資料範圍" })
    )
    expect(coverage.getByText("/eod")).toBeInTheDocument()
    expect(coverage.getByText("/intraday/bars")).toBeInTheDocument()
    expect(coverage.queryByText("/exchange-quotes")).not.toBeInTheDocument()
    expect(coverage.getByText("month：2023-01 ～ 2026-07")).toBeInTheDocument()
    expect(screen.getByText("TW:2330")).toBeInTheDocument()
  })

  it("contains keyboard focus and restores the prior focus", async () => {
    const trigger = document.createElement("button")
    document.body.append(trigger)
    trigger.focus()
    const { onClose, unmount } = renderDrawer()
    const dialog = screen.getByRole("dialog")
    const drawer = within(dialog)
    const close = drawer.getByRole("button", { name: "關閉詳情" })
    const buttons = drawer.getAllByRole("button")
    const copyId = buttons[buttons.length - 1]!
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

    for (const button of drawer.getAllByRole("button"))
      button.setAttribute("disabled", "")
    for (const link of drawer.getAllByRole("link"))
      link.setAttribute("tabindex", "-1")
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
