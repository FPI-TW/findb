import "@testing-library/jest-dom/vitest"
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"
import { ProviderWorkPanel } from "./ProviderWorkPanel"
import { providerWorkSchema } from "../../lib/admin-api"
import { SOURCE_PROVIDERS } from "../../lib/generated/provider-catalog"

const mocks = vi.hoisted(() => ({ query: vi.fn() }))
vi.mock("./delivery.queries", () => ({ useDeliveryResource: mocks.query }))
vi.mock("@tanstack/react-router", () => ({ useHydrated: () => true }))
afterEach(cleanup)

it("shows loading before any response and disables hidden polling", () => {
  mocks.query.mockReturnValue({
    data: undefined,
    isFetching: true,
    error: null,
    dataUpdatedAt: 0,
    refetch: vi.fn(),
  })
  render(<ProviderWorkPanel active={false} />)
  expect(screen.getByText("載入供應商佇列…")).toBeInTheDocument()
  expect(
    screen.queryByText("此供應商目前沒有等待或執行中的工作。")
  ).not.toBeInTheDocument()
  expect(mocks.query).toHaveBeenCalledWith(
    expect.objectContaining({ resource: "providerWork" }),
    false
  )
})

it("keeps FactSet available and selected when the queue is empty", () => {
  mocks.query.mockReturnValue({
    data: { resource: "providerWork", result: { data: [] } },
    isFetching: false,
    error: null,
    dataUpdatedAt: Date.now(),
    refetch: vi.fn(),
  })
  const { rerender } = render(<ProviderWorkPanel />)
  const factsetTab = screen.getByRole("tab", { name: "factset (0)" })
  fireEvent.click(factsetTab)
  rerender(<ProviderWorkPanel />)
  expect(factsetTab).toHaveAttribute("aria-selected", "true")
  expect(screen.getByText("此供應商目前沒有等待或執行中的工作。")).toBeVisible()
  expect(screen.queryByRole("table")).not.toBeInTheDocument()
})

it("isolates provider lists and preserves selection and FIFO order on refresh", () => {
  const queryResult = {
    data: {
      resource: "providerWork",
      result: {
        ...providerWorkSchema.parse({
          data: [
            {
              work_id: "019f98b5-ee0b-7b16-9a28-d8e2ed638a91",
              provider: "taifex",
              dataset_key: "tw_futures_eod",
              kind: "historical",
              trade_date: "2026-10-15",
              execution_profile: null,
              state: "recovery_blocked",
              active: true,
              stable_key: "historical:fixture",
              queue_order: 1,
              drain_only: false,
              position: null,
              attempt_number: 2,
              not_before: "2026-10-19T01:00:00Z",
              started_at: "2026-10-19T00:30:00Z",
              heartbeat_at: "2026-10-19T00:59:00Z",
              wait_reason: "recovery_required",
            },
            {
              work_id: "019f98b5-ee0b-7b16-9a28-d8e2ed638a92",
              provider: "taifex",
              dataset_key: "tw_futures_eod",
              kind: "daily",
              trade_date: "2026-10-16",
              execution_profile: "full_market",
              state: "queued",
              active: false,
              stable_key: "daily:full_market:fixture",
              queue_order: 2,
              drain_only: true,
              position: null,
              attempt_number: 1,
              not_before: "2099-10-19T01:00:00Z",
              heartbeat_at: null,
              wait_reason: "not_before",
            },
            {
              work_id: "019f98b5-ee0b-7b16-9a28-d8e2ed638a93",
              provider: "twelve_data",
              dataset_key: "us_equity_eod",
              kind: "daily",
              trade_date: "2026-10-16",
              execution_profile: "full_market",
              state: "queued",
              active: false,
              stable_key: "daily:full_market:following",
              queue_order: 3,
              drain_only: false,
              position: 1,
              attempt_number: 1,
              not_before: "2026-10-19T01:00:00Z",
              heartbeat_at: null,
              wait_reason: null,
            },
          ],
        }),
      },
    },
    isFetching: false,
    error: null,
    dataUpdatedAt: Date.now(),
    refetch: vi.fn(),
  }
  mocks.query.mockReturnValue(queryResult)
  const { rerender } = render(<ProviderWorkPanel />)
  const tabs = screen.getByRole("tablist", { name: "供應商工作佇列分頁" })
  expect(within(tabs).getAllByRole("tab")).toHaveLength(SOURCE_PROVIDERS.length)
  expect(screen.getByRole("tab", { name: "twelve_data (1)" })).toHaveAttribute(
    "aria-selected",
    "true"
  )
  expect(
    screen.getByRole("table", { name: "twelve_data 工作佇列" })
  ).toHaveTextContent("us_equity_eod")
  expect(screen.queryByText("tw_futures_eod")).not.toBeInTheDocument()
  expect(screen.getByText("第 1 位")).toBeInTheDocument()

  fireEvent.click(screen.getByRole("tab", { name: "taifex (2)" }))
  expect(screen.queryByText("us_equity_eod")).not.toBeInTheDocument()
  expect(screen.queryByText("第 1 位")).not.toBeInTheDocument()
  const rows = screen.getAllByRole("row")
  expect(rows[1]).toHaveTextContent("2026-10-15")
  expect(rows[2]).toHaveTextContent("2026-10-16")
  expect(
    screen.getByText("等待確認舊程序已停止並復原原工作")
  ).toBeInTheDocument()
  expect(screen.getByText("第 2 次執行")).toBeInTheDocument()
  // Times follow the browser's zone (UTC in tests) and name it; the raw value stays in dateTime.
  const heartbeat = screen.getByText("2026/10/19 00:59:00 [UTC]")
  expect(heartbeat.tagName).toBe("TIME")
  expect(heartbeat).toHaveAttribute("dateTime", "2026-10-19T00:59:00Z")
  expect(screen.getByText(/前$/)).toBeInTheDocument()
  expect(screen.getByText("僅排空原交付")).toBeInTheDocument()
  expect(screen.getByText("等待市場收盤或重試時間")).toBeInTheDocument()
  expect(
    screen.getByText("2099/10/19 01:00:00 [UTC]").parentElement
  ).toHaveTextContent("最早可執行：2099/10/19 01:00:00 [UTC]")
  // A claimed attempt shows when it began; a queued one shows none.
  expect(
    screen.getByText("2026/10/19 00:30:00 [UTC]").parentElement
  ).toHaveTextContent("開始執行：2026/10/19 00:30:00 [UTC]")
  expect(screen.getAllByText(/^開始執行：/)).toHaveLength(1)

  mocks.query.mockReturnValue({ ...queryResult, isFetching: true })
  rerender(<ProviderWorkPanel />)
  expect(screen.getByRole("tab", { name: "taifex (2)" })).toHaveAttribute(
    "aria-selected",
    "true"
  )
  expect(screen.getByRole("table", { name: "taifex 工作佇列" })).toBeVisible()

  mocks.query.mockReturnValue({
    ...queryResult,
    data: { resource: "providerWork", result: { data: [] } },
  })
  rerender(<ProviderWorkPanel />)
  expect(screen.getByRole("tab", { name: "taifex (0)" })).toHaveAttribute(
    "aria-selected",
    "true"
  )
  expect(screen.getByText("此供應商目前沒有等待或執行中的工作。")).toBeVisible()
  expect(screen.queryByRole("table")).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole("tab", { name: "finlab (0)" }))
  expect(screen.getByText("此供應商目前沒有等待或執行中的工作。")).toBeVisible()
})

it("distinguishes daily window, rotation progress and actual failure", () => {
  mocks.query.mockReturnValue({
    data: {
      resource: "providerWork",
      result: providerWorkSchema.parse({
        data: [
          {
            work_id: "019f98b5-ee0b-7b16-9a28-d8e2ed638a95",
            provider: "twelve_data",
            dataset_key: "us_equity_eod",
            kind: "daily",
            stable_key: "daily:full_market:fixture",
            trade_date: "2026-10-28",
            execution_profile: "full_market",
            state: "queued",
            queue_order: 5,
            position: null,
            active: false,
            drain_only: false,
            attempt_number: 42,
            not_before: "2026-10-29T10:00:00Z",
            heartbeat_at: null,
            wait_reason: "acquisition_window_closed",
            daily_runtime_window: {
              open: false,
              next_open_at: "2026-10-29T18:00:00+08:00",
              closes_at: null,
            },
            last_batch: {
              processed: 25,
              elapsed_seconds: 12.5,
              reason: "batch_yield",
              counts: { complete: 50, pending: 150, manual: 1 },
            },
            last_failure_code: "retry_exhausted",
          },
          {
            work_id: "01982886-b452-7c71-b166-cb74cfd1d0aa",
            provider: "twelve_data",
            lane: "default",
            dataset_key: "us_equity_eod",
            kind: "historical",
            stable_key: "historical:01982886-b452-7c71-b166-cb74cfd1d0ab",
            trade_date: "2026-10-27",
            execution_profile: null,
            state: "queued",
            queue_order: 6,
            position: null,
            active: false,
            drain_only: false,
            attempt_number: 3,
            not_before: "2026-10-29T10:00:00Z",
            heartbeat_at: null,
            wait_reason: "not_before",
            daily_runtime_window: null,
            last_batch: null,
            last_failure_code: "DEFERRED",
            last_failure_detail: {
              reason: "provider_retry",
              category: "blocked",
              http_status: 403,
            },
          },
        ],
      }),
    },
    isFetching: false,
    error: null,
    dataUpdatedAt: Date.now(),
    refetch: vi.fn(),
  })
  render(<ProviderWorkPanel />)
  fireEvent.click(screen.getByRole("tab", { name: "twelve_data (2)" }))
  expect(screen.getByText("每日抓取窗口外")).toBeVisible()
  expect(screen.getByText("第 42 次執行")).toBeVisible()
  expect(screen.getByText("最近批次：25 個成員 · 12.5 秒")).toBeVisible()
  // An offset value and a UTC value read in the same zone and format.
  const labels = screen
    .getAllByText("2026/10/29 10:00:00 [UTC]")
    // Collapse whitespace the way the text matcher does.
    .map(time => time.parentElement?.textContent?.replace(/\s+/g, " "))
  expect(labels).toContain("下次開窗：2026/10/29 10:00:00 [UTC]")
  expect(labels).toContain("最早可執行：2026/10/29 10:00:00 [UTC]")
  expect(screen.getByText("最近實際失敗：retry_exhausted")).toBeVisible()
  // A deferred historical date names its wait and the provider's class and status.
  expect(
    screen.getByText(
      "最近實際失敗：DEFERRED（provider_retry · blocked · HTTP 403）"
    )
  ).toBeVisible()
  expect(screen.getByText("完成 50 · 待處理 150 · 人工處理 1")).toBeVisible()
})
