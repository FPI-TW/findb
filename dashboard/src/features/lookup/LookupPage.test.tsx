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
import type { ReactNode } from "react"

import {
  chooseSelectOption,
  closeSelect,
  openSelect,
} from "../../test-utils/select"
import { DEFAULT_SEARCH } from "./config"
import type { LookupSearch } from "./types"

const mocks = vi.hoisted(() => ({
  loadAllLookupItems: vi.fn(),
  loadLookupPage: vi.fn(),
  loadIndexes: vi.fn(),
  loadDatasets: vi.fn(),
}))

vi.mock("./data", () => mocks)

import { LookupPage } from "./LookupPage"

const INSTRUMENT_SEARCH: LookupSearch = { ...DEFAULT_SEARCH, ds: "instruments" }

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

function dataset(
  key: string,
  market: string,
  operation: string,
  start: string | null,
  end: string | null,
  count: number
) {
  return {
    dataset_key: key,
    display_name: key,
    market,
    asset_class: "equity",
    frequency: "daily",
    data_kind: "eod",
    interval: "1d",
    operation_id: operation,
    volume_unit: "share",
    availability: "available",
    coverage: {
      coverage_start_date: start,
      coverage_end_date: end,
      instrument_count: count,
    },
  }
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
  mocks.loadDatasets.mockReset().mockResolvedValue([
    dataset(
      "tw_equity_eod",
      "TW",
      "list_eod",
      "2003-01-02",
      "2026-11-28",
      1986
    ),
    dataset(
      "tw_equity_bar_1m",
      "TW",
      "list_intraday_bars",
      "2023-01-03",
      "2026-11-28",
      1900
    ),
    dataset(
      "hk_equity_eod",
      "HK",
      "list_eod",
      "2026-10-21",
      "2026-11-28",
      2737
    ),
    {
      ...dataset("hk_index_eod", "HK", "list_eod", null, null, 0),
      availability: "configured_empty",
    },
  ])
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
      <LookupPage search={INSTRUMENT_SEARCH} updateSearch={updateSearch} />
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
      ...INSTRUMENT_SEARCH,
      id: "instrument-1",
    })
  })

  it("names asset classes in the filter and the table, filtering by key", async () => {
    const updateSearch = vi.fn()
    renderWithQuery(
      <LookupPage search={INSTRUMENT_SEARCH} updateSearch={updateSearch} />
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

  it("keeps the same instrument query when opening and closing details", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    })
    const renderPage = (id: string) => (
      <QueryClientProvider client={client}>
        <LookupPage
          search={{ ...INSTRUMENT_SEARCH, id }}
          updateSearch={vi.fn()}
        />
      </QueryClientProvider>
    )
    const { rerender } = render(renderPage(""))
    await screen.findByText("台積電")
    rerender(renderPage("instrument-1"))
    await screen.findByRole("dialog")
    rerender(renderPage(""))
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
    expect(mocks.loadLookupPage).toHaveBeenCalledTimes(1)
  })

  it("maps DataTable sorting and pagination back to the existing API search", async () => {
    const updateSearch = vi.fn()
    renderWithQuery(
      <LookupPage search={INSTRUMENT_SEARCH} updateSearch={updateSearch} />
    )

    await screen.findByText("台積電")
    fireEvent.click(screen.getByRole("button", { name: /依Name排序/ }))
    expect(updateSearch).toHaveBeenCalledWith({
      ...INSTRUMENT_SEARCH,
      sb: "name",
      sd: "asc",
      p: 1,
      id: "",
    })

    updateSearch.mockClear()
    fireEvent.click(screen.getByRole("button", { name: "下一頁" }))
    expect(updateSearch).toHaveBeenCalledWith({
      ...INSTRUMENT_SEARCH,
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
      <LookupPage search={INSTRUMENT_SEARCH} updateSearch={vi.fn()} />
    )

    expect(screen.getByText("正在載入金融商品")).toBeInTheDocument()
    rejectRequest?.(new Error("查詢失敗"))
    expect(await screen.findByRole("alert")).toHaveTextContent("查詢失敗")
    expect(screen.queryByText("沒有符合條件的標的")).not.toBeInTheDocument()
  })

  it("uses a new query key when the validated search changes", async () => {
    const updateSearch = vi.fn()
    const { rerender } = renderWithQuery(
      <LookupPage search={INSTRUMENT_SEARCH} updateSearch={updateSearch} />
    )
    await screen.findByText("台積電")

    const nextSearch = { ...INSTRUMENT_SEARCH, q: "2330" }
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
    const search = { ...INSTRUMENT_SEARCH, p: 9 }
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
      <LookupPage search={INSTRUMENT_SEARCH} updateSearch={updateSearch} />
    )
    await screen.findByText("台積電")
    fireEvent.click(screen.getByRole("tab", { name: "恆生指數成分股" }))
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
          search={{ ...INSTRUMENT_SEARCH, ds: "indexes" }}
          updateSearch={updateSearch}
        />
      </QueryClientProvider>
    )
    expect(await screen.findByTitle("複製 00011.13")).toBeInTheDocument()
    expect(screen.getByTitle("複製 50")).toBeInTheDocument()
    expect(screen.getByText("金融業")).toBeInTheDocument()
    expect(mocks.loadLookupPage).not.toHaveBeenCalled()
  })

  it("lists each dataset's stored range, filtered by market and dataset", async () => {
    renderWithQuery(
      <LookupPage search={DEFAULT_SEARCH} updateSearch={vi.fn()} />
    )
    // The time-range tab comes first and is what Lookup opens on.
    const tabs = screen.getAllByRole("tab")
    expect(tabs.map(tab => tab.textContent)).toEqual([
      "資料集時間範圍",
      "標的",
      "恆生指數成分股",
    ])
    expect(tabs[0]).toHaveAttribute("aria-selected", "true")
    const table = await screen.findByRole("table", { name: "資料集時間範圍" })
    expect(within(table).getAllByRole("row")).toHaveLength(5)
    expect(within(table).getByText("/intraday/bars")).toBeInTheDocument()
    expect(within(table).getByText("2003-01-02")).toBeInTheDocument()
    expect(within(table).getByText("尚無資料")).toBeInTheDocument()
    expect(mocks.loadLookupPage).not.toHaveBeenCalled()

    chooseSelectOption(screen.getByRole("combobox", { name: "市場" }), "HK")
    expect(within(table).getAllByRole("row")).toHaveLength(3)
    expect(within(table).queryByText("2003-01-02")).not.toBeInTheDocument()
    expect(
      openSelect(screen.getByRole("combobox", { name: "資料集" }))
    ).toHaveLength(3)
    closeSelect()

    chooseSelectOption(screen.getByRole("combobox", { name: "市場" }), "TW")
    const datasetSelect = screen.getByRole("combobox", { name: "資料集" })
    fireEvent.keyDown(datasetSelect, { key: "Enter" })
    const option = screen.getByRole("option", {
      name: "台股 1 分 K tw_equity_bar_1m",
    })
    fireEvent.click(option)
    expect(datasetSelect).toHaveTextContent(/^台股 1 分 K$/)
    expect(within(table).getByText("台股 1 分 K")).toBeInTheDocument()
    expect(within(table).getByText("tw_equity_bar_1m")).toBeInTheDocument()
    expect(within(table).getAllByRole("row")).toHaveLength(2)
    expect(within(table).getByText("2023-01-03")).toBeInTheDocument()
  })
})
