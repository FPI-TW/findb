import { useQuery } from "@tanstack/react-query"
import type { ColumnDef } from "@tanstack/react-table"
import { Clipboard, LineChart, RefreshCw, X } from "lucide-react"
import { useEffect, useRef } from "react"

import { DataTable } from "../../components/data-table"
import { Alert, AlertDescription } from "../../components/ui/alert"
import { Button } from "../../components/ui/button"
import { Skeleton } from "../../components/ui/skeleton"
import { assetClassLabel } from "../../lib/vocabulary"
import {
  loadEod,
  loadExchangeQuotes,
  loadInstrumentFlows,
  loadIntradayBars,
  loadIntradayTicks,
} from "./data"
import { FuturesFeed } from "./FuturesFeed"
import type {
  DateCoverage,
  EodRow,
  ExchangeQuoteRow,
  FlowRow,
  Instrument,
  IntradayBarRow,
  IntradayTickRow,
} from "./types"
import { apiSymbol, monthRange } from "./utils"

function focusableElements(container: HTMLElement): HTMLElement[] {
  return Array.from(
    container.querySelectorAll<HTMLElement>(
      "button, [href], input, select, textarea, [tabindex]"
    )
  ).filter(element => {
    if (
      element.tabIndex < 0 ||
      element.matches(":disabled") ||
      (element instanceof HTMLInputElement && element.type === "hidden") ||
      element.closest('[hidden], [aria-hidden="true"]')
    ) {
      return false
    }
    for (
      let current: HTMLElement | null = element;
      current && current !== container.parentElement;
      current = current.parentElement
    ) {
      const style = window.getComputedStyle(current)
      if (style.display === "none" || style.visibility === "hidden")
        return false
    }
    return true
  })
}

function LoadingFeed() {
  return (
    <div className="space-y-2" role="status" aria-live="polite">
      <span className="sr-only">正在載入明細</span>
      <Skeleton className="h-4 w-full" />
      <Skeleton className="h-4 w-4/5" />
      <Skeleton className="h-4 w-3/5" />
    </div>
  )
}

function FeedError({ message, retry }: { message: string; retry: () => void }) {
  return (
    <Alert variant="destructive">
      <AlertDescription className="flex flex-wrap items-center justify-between gap-2">
        <span>{message}</span>
        <Button type="button" size="sm" variant="outline" onClick={retry}>
          <RefreshCw />
          重試
        </Button>
      </AlertDescription>
    </Alert>
  )
}

const EOD_COLUMNS: ColumnDef<EodRow, unknown>[] = [
  {
    accessorKey: "trade_date",
    header: "交易日",
    cell: ({ row }) => row.original.trade_date,
  },
  {
    accessorKey: "close",
    header: "收盤價",
    cell: ({ row }) => row.original.close ?? "—",
  },
  {
    accessorKey: "volume",
    header: "成交量",
    cell: ({ row }) => row.original.volume ?? "—",
  },
]

function display(value: string | number | null | undefined) {
  return value === null || value === undefined || value === "" ? "—" : value
}

const INTRADAY_BAR_COLUMNS: ColumnDef<IntradayBarRow, unknown>[] = [
  {
    accessorKey: "bar_start_time",
    header: "K 棒開始",
    cell: ({ row }) => row.original.bar_start_time,
  },
  {
    accessorKey: "close",
    header: "收盤價",
    cell: ({ row }) => display(row.original.close),
  },
  {
    accessorKey: "volume",
    header: "成交量（張）",
    cell: ({ row }) => display(row.original.volume),
  },
]

const INTRADAY_TICK_COLUMNS: ColumnDef<IntradayTickRow, unknown>[] = [
  {
    accessorKey: "trade_time",
    header: "成交時間",
    cell: ({ row }) => row.original.trade_time,
  },
  {
    accessorKey: "price",
    header: "成交價",
    cell: ({ row }) => display(row.original.price),
  },
  {
    accessorKey: "volume",
    header: "成交量（張）",
    cell: ({ row }) => display(row.original.volume),
  },
]

const EXCHANGE_QUOTE_COLUMNS: ColumnDef<ExchangeQuoteRow, unknown>[] = [
  {
    accessorKey: "trade_date",
    header: "交易日",
    cell: ({ row }) => row.original.trade_date,
  },
  {
    accessorKey: "close",
    header: "收盤價",
    cell: ({ row }) => display(row.original.close),
  },
  {
    id: "bid_ask",
    header: "買價／賣價",
    cell: ({ row }) =>
      `${display(row.original.bid)} / ${display(row.original.ask)}`,
  },
  {
    accessorKey: "trading_status",
    header: "成交狀態",
    cell: ({ row }) =>
      row.original.trading_status === "traded" ? "有成交" : "無成交",
  },
]

const FLOW_COLUMNS: ColumnDef<FlowRow, unknown>[] = [
  {
    accessorKey: "trade_date",
    header: "交易日",
    cell: ({ row }) => row.original.trade_date,
  },
  {
    accessorKey: "board",
    header: "交易所",
    cell: ({ row }) => row.original.board,
  },
  {
    accessorKey: "total_net",
    header: "三大法人買賣超（股）",
    cell: ({ row }) => row.original.total_net.toLocaleString(),
  },
]

/** One kind of data the instrument has, with the endpoint that serves it. */
function coverageRows(item: Instrument) {
  const { coverage } = item
  const rows: Array<{
    label: string
    endpoint: string
    range: DateCoverage | null | undefined
    note?: string
  }> = [
    { label: "日 K", endpoint: "/eod", range: coverage.eod },
    {
      label: "期貨合約行情",
      endpoint: "/futures/eod",
      range: coverage.futures,
    },
    {
      label: "盤中 K 線",
      endpoint: "/intraday/bars",
      range: coverage.intraday_bars,
    },
    {
      label: "逐筆成交",
      endpoint: "/intraday/ticks",
      range: coverage.intraday_ticks,
    },
    {
      label: "交易所官方行情",
      endpoint: "/exchange-quotes",
      range: coverage.exchange_quotes,
    },
    {
      label: "三大法人買賣超",
      endpoint: "/institutional-flows",
      range: coverage.institutional_flows,
    },
  ]
  const intraday = coverage.intraday_bars ?? coverage.intraday_ticks
  if (intraday) {
    rows.push({
      label: "盤中 Parquet 下載",
      endpoint: "/intraday/downloads",
      range: intraday,
      note: `month：${monthRange(intraday)}`,
    })
  }
  return rows.filter(row => row.range)
}

function Feed<T>({
  label,
  data,
  columns,
  isLoading,
  isRefreshing,
  error,
  retry,
}: {
  label: string
  data: T[]
  columns: ColumnDef<T, unknown>[]
  isLoading: boolean
  isRefreshing: boolean
  error: unknown
  retry: () => void
}) {
  return (
    <DataTable
      ariaLabel={label}
      caption={label}
      columns={columns}
      data={data}
      emptyState={`目前沒有${label}。`}
      error={error}
      errorState={
        <FeedError
          message={error instanceof Error ? error.message : `無法載入${label}`}
          retry={retry}
        />
      }
      getRowId={(_row, index) => `${label}-${index}`}
      isLoading={isLoading}
      isRefreshing={isRefreshing}
      loadingState={<LoadingFeed />}
      tableClassName="min-w-[420px]"
    />
  )
}

function RecentSection({
  id,
  title,
  children,
}: {
  id: string
  title: string
  children: React.ReactNode
}) {
  return (
    <section aria-labelledby={id}>
      <h3
        id={id}
        className="mb-3 flex items-center gap-2 text-sm font-semibold"
      >
        <LineChart size={16} />
        {title}
      </h3>
      {children}
    </section>
  )
}

export function DetailDrawer({
  item,
  onClose,
  onCopied,
}: {
  item: Instrument | null
  onClose: () => void
  onCopied: (message: string) => void
}) {
  const drawerRef = useRef<HTMLElement>(null)
  const priorFocusRef = useRef<HTMLElement | null>(null)
  const id = item?.instrument_id ?? ""
  const isFuture = item?.asset_class === "future"
  const hasEod = Boolean(item?.coverage.eod) && !isFuture
  const hasBars = Boolean(item?.coverage.intraday_bars)
  const hasTicks = Boolean(item?.coverage.intraday_ticks)
  const hasQuotes = Boolean(item?.coverage.exchange_quotes)
  const hasFlows = Boolean(item?.coverage.institutional_flows)
  const eodQuery = useQuery({
    queryKey: ["lookup-detail", "eod", id],
    queryFn: ({ signal }) => loadEod(id, signal),
    enabled: Boolean(id && hasEod),
  })
  const barsQuery = useQuery({
    queryKey: ["lookup-detail", "intraday-bars", id],
    queryFn: ({ signal }) => loadIntradayBars(id, signal),
    enabled: Boolean(id && hasBars),
  })
  const ticksQuery = useQuery({
    queryKey: ["lookup-detail", "intraday-ticks", id],
    queryFn: ({ signal }) => loadIntradayTicks(id, signal),
    enabled: Boolean(id && hasTicks),
  })
  const quotesQuery = useQuery({
    queryKey: ["lookup-detail", "exchange-quotes", id],
    queryFn: ({ signal }) => loadExchangeQuotes(id, signal),
    enabled: Boolean(id && hasQuotes),
  })
  const flowsQuery = useQuery({
    queryKey: ["lookup-detail", "institutional-flows", id],
    queryFn: ({ signal }) => loadInstrumentFlows(id, signal),
    enabled: Boolean(id && hasFlows),
  })

  useEffect(() => {
    if (!item) return
    priorFocusRef.current =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null
    window.requestAnimationFrame(() => drawerRef.current?.focus())
    return () => priorFocusRef.current?.focus()
  }, [item])

  if (!item) return null

  async function copy(value: string, label: string) {
    try {
      await navigator.clipboard.writeText(value)
      onCopied(`${label}已複製`)
    } catch {
      onCopied("無法存取剪貼簿")
    }
  }

  function handleKeyDown(event: React.KeyboardEvent<HTMLElement>) {
    if (event.key === "Escape") {
      event.preventDefault()
      onClose()
      return
    }
    if (event.key !== "Tab") return
    const drawer = drawerRef.current
    if (!drawer) return
    const focusable = focusableElements(drawer)
    if (!focusable.length) {
      event.preventDefault()
      drawer.focus()
      return
    }
    const first = focusable[0]
    const last = focusable[focusable.length - 1]
    const activeIndex = focusable.indexOf(document.activeElement as HTMLElement)
    if (document.activeElement === drawer || activeIndex === -1) {
      event.preventDefault()
      ;(event.shiftKey ? last : first)?.focus()
    } else if (event.shiftKey && document.activeElement === first) {
      event.preventDefault()
      last?.focus()
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault()
      first?.focus()
    }
  }

  const meta = [
    ["市場", item.market],
    ["資產類別", assetClassLabel(item.asset_class)],
    ["幣別", item.currency],
    ["時區", item.timezone],
    ["狀態", item.status],
    ["API 代號（MARKET:SYMBOL）", apiSymbol(item)],
    ["Instrument ID", item.instrument_id],
  ]

  return (
    <>
      <button
        type="button"
        className="fixed inset-0 z-40 cursor-default bg-black/35 backdrop-blur-xs"
        aria-label="關閉詳情"
        tabIndex={-1}
        onClick={onClose}
      />
      <aside
        ref={drawerRef}
        className="fixed inset-y-0 right-0 z-50 flex w-full max-w-xl flex-col overflow-hidden border-l border-line bg-surface shadow-2xl outline-none"
        role="dialog"
        aria-modal="true"
        aria-labelledby="lookup-detail-title"
        tabIndex={-1}
        onKeyDown={handleKeyDown}
      >
        <header className="flex items-start justify-between gap-4 border-b border-line p-5">
          <div className="min-w-0">
            <p className="font-mono text-xs tracking-widest text-accent uppercase">
              Instrument
            </p>
            <h2
              id="lookup-detail-title"
              className="mt-1 truncate text-xl font-semibold"
            >
              {item.symbol}
            </h2>
            <p className="mt-1 text-sm text-muted">{item.name ?? ""}</p>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            aria-label="關閉詳情"
            onClick={onClose}
          >
            <X />
          </Button>
        </header>
        <div className="flex-1 space-y-6 overflow-y-auto p-5">
          <section aria-labelledby="lookup-meta-heading">
            <h3 id="lookup-meta-heading" className="mb-3 text-sm font-semibold">
              基本資訊
            </h3>
            <dl className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              {meta.map(([label, value]) => (
                <div
                  key={label ?? "meta"}
                  className="rounded-lg bg-surface-soft px-3 py-2"
                >
                  <dt className="text-xs text-muted">{label}</dt>
                  <dd className="mt-1 break-all font-mono text-sm">
                    {value ?? "—"}
                  </dd>
                </div>
              ))}
            </dl>
            <div className="mt-3 flex flex-wrap gap-2">
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => void copy(apiSymbol(item), "MARKET:SYMBOL")}
              >
                <Clipboard />
                複製 MARKET:SYMBOL
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => void copy(item.symbol, "Symbol")}
              >
                <Clipboard />
                複製 Symbol
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => void copy(id, "ID")}
              >
                <Clipboard />
                複製 ID
              </Button>
            </div>
          </section>

          <section aria-labelledby="lookup-coverage-heading">
            <h3
              id="lookup-coverage-heading"
              className="mb-1 text-sm font-semibold"
            >
              API 資料範圍
            </h3>
            <p className="mb-3 text-xs text-muted">
              各端點已儲存的第一天與最新一天（交易所當地日期），可作為
              start_date／end_date 的範圍。
            </p>
            {coverageRows(item).length ? (
              <dl className="grid grid-cols-1 gap-2">
                {coverageRows(item).map(row => (
                  <div
                    key={row.endpoint}
                    className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 rounded-lg bg-surface-soft px-3 py-2"
                  >
                    <dt className="text-sm">
                      {row.label}{" "}
                      <code className="text-xs text-muted">{row.endpoint}</code>
                    </dt>
                    <dd className="font-mono text-sm">
                      {row.note ??
                        `${row.range?.first_date} ～ ${row.range?.latest_date}`}
                    </dd>
                  </div>
                ))}
              </dl>
            ) : (
              <p className="text-sm text-muted">此商品目前沒有已儲存的資料。</p>
            )}
          </section>

          {isFuture ? (
            <FuturesFeed
              key={id}
              productCode={item.symbol}
              latestDate={item.coverage.futures?.latest_date ?? null}
            />
          ) : (
            <section aria-labelledby="lookup-eod-heading">
              <h3
                id="lookup-eod-heading"
                className="mb-3 flex items-center gap-2 text-sm font-semibold"
              >
                <LineChart size={16} />
                EOD 最近資料
              </h3>
              {hasEod ? (
                <Feed
                  label="EOD 資料"
                  data={eodQuery.data ?? []}
                  columns={EOD_COLUMNS}
                  error={eodQuery.error}
                  isLoading={eodQuery.isPending}
                  isRefreshing={eodQuery.isFetching && !eodQuery.isPending}
                  retry={() => void eodQuery.refetch()}
                />
              ) : (
                <p className="text-sm text-muted">
                  此商品沒有 active EOD dataset coverage。
                </p>
              )}
            </section>
          )}

          {hasBars && (
            <RecentSection
              id="lookup-bars-heading"
              title="盤中 K 線（最新交易日前 10 根）"
            >
              <Feed
                label="盤中 K 線"
                data={barsQuery.data ?? []}
                columns={INTRADAY_BAR_COLUMNS}
                error={barsQuery.error}
                isLoading={barsQuery.isPending}
                isRefreshing={barsQuery.isFetching && !barsQuery.isPending}
                retry={() => void barsQuery.refetch()}
              />
            </RecentSection>
          )}

          {hasTicks && (
            <RecentSection
              id="lookup-ticks-heading"
              title="逐筆成交（最新交易日前 10 筆）"
            >
              <Feed
                label="逐筆成交"
                data={ticksQuery.data ?? []}
                columns={INTRADAY_TICK_COLUMNS}
                error={ticksQuery.error}
                isLoading={ticksQuery.isPending}
                isRefreshing={ticksQuery.isFetching && !ticksQuery.isPending}
                retry={() => void ticksQuery.refetch()}
              />
            </RecentSection>
          )}

          {hasQuotes && (
            <RecentSection
              id="lookup-quotes-heading"
              title="交易所官方行情（最近 5 日）"
            >
              <Feed
                label="交易所官方行情"
                data={quotesQuery.data ?? []}
                columns={EXCHANGE_QUOTE_COLUMNS}
                error={quotesQuery.error}
                isLoading={quotesQuery.isPending}
                isRefreshing={quotesQuery.isFetching && !quotesQuery.isPending}
                retry={() => void quotesQuery.refetch()}
              />
            </RecentSection>
          )}

          {hasFlows && (
            <RecentSection
              id="lookup-flows-heading"
              title="三大法人買賣超（最近 5 筆）"
            >
              <Feed
                label="三大法人買賣超"
                data={flowsQuery.data ?? []}
                columns={FLOW_COLUMNS}
                error={flowsQuery.error}
                isLoading={flowsQuery.isPending}
                isRefreshing={flowsQuery.isFetching && !flowsQuery.isPending}
                retry={() => void flowsQuery.refetch()}
              />
            </RecentSection>
          )}
        </div>
      </aside>
    </>
  )
}
