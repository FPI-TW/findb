import "@testing-library/jest-dom/vitest"

import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import type { ReactNode } from "react"

import { DEFAULT_SEARCH } from "./config"

const mocks = vi.hoisted(() => ({
  loadAllLookupItems: vi.fn(),
  loadLookupPage: vi.fn(),
  loadEod: vi.fn(),
  loadIndexes: vi.fn(),
  loadFlowCodes: vi.fn(),
}))

vi.mock("./data", () => mocks)

import { LookupPage } from "./LookupPage"

const response = {
  success: true as const,
  data: [
    {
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
        intraday_bars: {
          first_date: "2023-01-03",
          latest_date: "2026-07-21",
        },
      },
    },
  ],
  pagination: {
    page: 1,
    page_size: 50,
    total_records: 101,
    total_pages: 3,
    next_cursor: null,
  },
  facets: {
    markets: ["TW"],
    asset_classes: ["equity"],
    statuses: ["active"],
  },
}

function renderWithQuery(ui: ReactNode) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  })
  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>
  )
}

beforeEach(() => {
  localStorage.clear()
  mocks.loadLookupPage.mockReset().mockResolvedValue(response)
  mocks.loadAllLookupItems.mockReset().mockResolvedValue(response.data)
  mocks.loadEod.mockReset().mockResolvedValue([])
  mocks.loadIndexes.mockReset().mockResolvedValue([
    {
      code: "00011.13",
      name_en: "Hang Seng Composite Industry Index - Financials",
      name_zh: "恒生綜合行業指數 - 金融業",
      series: "hsci",
      parent_code: "00011.00",
      classification: {
        scheme: "hsics",
        code: "50",
        name_en: "Financials",
        name_zh: "金融業",
      },
      history_start: "2026-10-02",
      observed_from: "2026-10-02",
      latest_report_date: "2026-11-27",
      constituent_count: 80,
    },
  ])
  mocks.loadFlowCodes.mockReset().mockResolvedValue([
    {
      trade_date: "2026-11-27",
      board: "TWSE",
      symbol: "030001",
      name: "元大購01",
      instrument: null,
      total_net: -5000,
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

describe("LookupPage", () => {
  it("uses a pinned detail action and keeps identifier copy separate", async () => {
    const updateSearch = vi.fn()
    renderWithQuery(
      <LookupPage search={DEFAULT_SEARCH} updateSearch={updateSearch} />
    )

    await screen.findByText("台積電")
    expect(
      screen.getByRole("button", { name: "查看 2330 詳情" })
    ).toBeInTheDocument()
    const detailHeader = screen.getByRole("columnheader", { name: /詳細/ })
    expect(detailHeader.style.right).toBe("0px")

    const nameCell = screen.getByRole("cell", { name: "台積電" })
    expect(nameCell.querySelectorAll("button")).toHaveLength(0)

    expect(screen.getByRole("cell", { name: "2026-07-21" })).toBeInTheDocument()
    fireEvent.click(screen.getByTitle("複製 TW:2330"))
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith("TW:2330")
    expect(updateSearch).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole("button", { name: "查看 2330 詳情" }))
    expect(updateSearch).toHaveBeenCalledWith({
      ...DEFAULT_SEARCH,
      id: "instrument-1",
    })
  })

  it("names asset classes in the filter and the table, filtering by key", async () => {
    const updateSearch = vi.fn()
    renderWithQuery(
      <LookupPage search={DEFAULT_SEARCH} updateSearch={updateSearch} />
    )

    expect(
      await screen.findByRole("cell", { name: "股票(equity)" })
    ).toBeInTheDocument()
    const filter = screen.getByRole("combobox", { name: "類別" })
    fireEvent.keyDown(filter, { key: "Enter" })
    fireEvent.click(screen.getByRole("option", { name: "股票(equity)" }))
    expect(updateSearch).toHaveBeenCalledWith(
      expect.objectContaining({ ac: "equity", p: 1 })
    )
  })

  it("maps DataTable sorting and pagination back to the existing API search", async () => {
    const updateSearch = vi.fn()
    renderWithQuery(
      <LookupPage search={DEFAULT_SEARCH} updateSearch={updateSearch} />
    )

    await screen.findByText("台積電")
    fireEvent.click(screen.getByRole("button", { name: /依Name排序/ }))
    expect(updateSearch).toHaveBeenCalledWith({
      ...DEFAULT_SEARCH,
      sb: "name",
      sd: "asc",
      p: 1,
      id: "",
    })

    updateSearch.mockClear()
    fireEvent.click(screen.getByRole("button", { name: "下一頁" }))
    expect(updateSearch).toHaveBeenCalledWith({
      ...DEFAULT_SEARCH,
      p: 2,
      id: "",
    })
  })

  it("keeps the initial skeleton and reports a query error without rendering empty state", async () => {
    let rejectRequest: ((reason: Error) => void) | undefined
    mocks.loadLookupPage.mockImplementation(
      () =>
        new Promise((_, reject) => {
          rejectRequest = reject
        })
    )
    renderWithQuery(
      <LookupPage search={DEFAULT_SEARCH} updateSearch={vi.fn()} />
    )

    expect(screen.getByText("正在載入金融商品")).toBeInTheDocument()
    rejectRequest?.(new Error("查詢失敗"))
    expect(await screen.findByRole("alert")).toHaveTextContent("查詢失敗")
    expect(screen.queryByText("沒有符合條件的標的")).not.toBeInTheDocument()
  })

  it("uses a new query key when the validated search changes", async () => {
    const updateSearch = vi.fn()
    const { rerender } = renderWithQuery(
      <LookupPage search={DEFAULT_SEARCH} updateSearch={updateSearch} />
    )
    await screen.findByText("台積電")

    const nextSearch = { ...DEFAULT_SEARCH, q: "2330" }
    rerender(
      <QueryClientProvider
        client={
          new QueryClient({
            defaultOptions: { queries: { retry: false, gcTime: 0 } },
          })
        }
      >
        <LookupPage search={nextSearch} updateSearch={updateSearch} />
      </QueryClientProvider>
    )
    await waitFor(() =>
      expect(mocks.loadLookupPage).toHaveBeenCalledWith(
        nextSearch,
        expect.any(AbortSignal)
      )
    )
  })

  it("replaces an out-of-range page with the final available page", async () => {
    const updateSearch = vi.fn()
    const search = { ...DEFAULT_SEARCH, p: 9 }
    renderWithQuery(<LookupPage search={search} updateSearch={updateSearch} />)

    await waitFor(() =>
      expect(updateSearch).toHaveBeenCalledWith({
        ...search,
        p: 3,
        id: "",
      })
    )
  })

  it("switches tabs through the search and does not query instruments elsewhere", async () => {
    const updateSearch = vi.fn()
    const { rerender } = renderWithQuery(
      <LookupPage search={DEFAULT_SEARCH} updateSearch={updateSearch} />
    )
    await screen.findByText("台積電")
    fireEvent.click(screen.getByRole("tab", { name: "恒生指數代碼" }))
    expect(updateSearch).toHaveBeenCalledWith(
      expect.objectContaining({ ds: "indexes", q: "", p: 1, id: "" })
    )

    mocks.loadLookupPage.mockClear()
    rerender(
      <QueryClientProvider
        client={
          new QueryClient({
            defaultOptions: { queries: { retry: false, gcTime: 0 } },
          })
        }
      >
        <LookupPage
          search={{ ...DEFAULT_SEARCH, ds: "indexes" }}
          updateSearch={updateSearch}
        />
      </QueryClientProvider>
    )
    expect(await screen.findByTitle("複製 00011.13")).toBeInTheDocument()
    expect(screen.getByTitle("複製 50")).toBeInTheDocument()
    expect(screen.getByText("金融業")).toBeInTheDocument()
    expect(mocks.loadLookupPage).not.toHaveBeenCalled()
  })

  it("looks up flow codes, including warrants without an instrument", async () => {
    renderWithQuery(
      <LookupPage
        search={{ ...DEFAULT_SEARCH, ds: "flows", q: "030001" }}
        updateSearch={vi.fn()}
      />
    )
    expect(await screen.findByText("元大購01")).toBeInTheDocument()
    expect(screen.getByText("無（用 symbols 查詢）")).toBeInTheDocument()
    expect(mocks.loadFlowCodes).toHaveBeenCalledWith(
      "030001",
      "desc",
      20,
      expect.any(AbortSignal)
    )
    expect(mocks.loadFlowCodes).toHaveBeenCalledWith(
      "030001",
      "asc",
      1,
      expect.any(AbortSignal)
    )
  })

  it("explains an invalid flow code without calling the API", () => {
    renderWithQuery(
      <LookupPage
        search={{ ...DEFAULT_SEARCH, ds: "flows", q: "23-30" }}
        updateSearch={vi.fn()}
      />
    )
    expect(screen.getByRole("alert")).toHaveTextContent(
      "「23-30」不是 4 到 6 碼的英數代號。"
    )
    expect(mocks.loadFlowCodes).not.toHaveBeenCalled()
  })
})
