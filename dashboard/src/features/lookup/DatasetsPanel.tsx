import { useQuery } from "@tanstack/react-query"
import type { ColumnDef } from "@tanstack/react-table"
import { Database, RefreshCw } from "lucide-react"
import { useMemo, useState, type ReactNode } from "react"

import { DatasetLabel } from "../../components/DatasetLabel"
import { DataTable } from "../../components/data-table"
import { Alert, AlertDescription, AlertTitle } from "../../components/ui/alert"
import { Badge } from "../../components/ui/badge"
import { Button } from "../../components/ui/button"
import { Card, CardContent } from "../../components/ui/card"
import { Label } from "../../components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "../../components/ui/select"
import { Skeleton } from "../../components/ui/skeleton"
import { datasetLabel } from "../../lib/vocabulary"
import { loadDatasets } from "./data"
import type { ServeDataset } from "./types"

/** The Serve path each dataset's `operation_id` reads. */
export const OPERATION_PATHS: Readonly<Record<string, string>> = {
  list_eod: "/eod",
  list_futures_eod: "/futures/eod",
  list_intraday_bars: "/intraday/bars",
  list_intraday_ticks: "/intraday/ticks",
  list_exchange_quotes: "/exchange-quotes",
  list_institutional_flows: "/institutional-flows",
  list_institutional_flow_summary: "/institutional-flows/summary",
  list_corporate_actions: "/corporate-actions",
}

const ALL = "ALL"

function FilterSelect({
  id,
  label,
  value,
  options,
  onChange,
}: {
  id: string
  label: string
  value: string
  options: { value: string; label: string; content?: ReactNode }[]
  onChange: (value: string) => void
}) {
  return (
    <div className="min-w-0 space-y-1.5">
      <Label htmlFor={id}>{label}</Label>
      <Select value={value} onValueChange={onChange}>
        <SelectTrigger id={id} size="sm">
          <SelectValue>
            {options.find(option => option.value === value)?.label ?? "全部"}
          </SelectValue>
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={ALL}>全部</SelectItem>
          {options.map(option => (
            <SelectItem key={option.value} value={option.value}>
              {option.content ?? option.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  )
}

const columns: ColumnDef<ServeDataset, unknown>[] = [
  {
    accessorKey: "dataset_key",
    header: "資料集",
    meta: { minWidth: 270, wrap: true, mobileWide: true },
    cell: ({ row }) => <DatasetLabel datasetKey={row.original.dataset_key} />,
  },
  {
    accessorKey: "market",
    header: "市場",
    meta: { width: 90 },
    cell: ({ row }) => row.original.market,
  },
  {
    accessorKey: "interval",
    header: "頻率",
    meta: { width: 90 },
    cell: ({ row }) => row.original.interval,
  },
  {
    id: "start",
    header: "最早交易日",
    accessorFn: row => row.coverage.coverage_start_date,
    cell: ({ row }) => (
      <span className="font-mono">
        {row.original.coverage.coverage_start_date ?? "—"}
      </span>
    ),
  },
  {
    id: "end",
    header: "最新交易日",
    accessorFn: row => row.coverage.coverage_end_date,
    cell: ({ row }) => (
      <span className="font-mono">
        {row.original.coverage.coverage_end_date ?? "—"}
      </span>
    ),
  },
  {
    accessorKey: "availability",
    header: "狀態",
    cell: ({ row }) =>
      row.original.availability === "available" ? (
        <Badge variant="success">有資料</Badge>
      ) : (
        <Badge variant="outline">尚無資料</Badge>
      ),
  },
  {
    id: "instruments",
    header: "標的數",
    accessorFn: row => row.coverage.instrument_count,
    meta: { width: 100, align: "right" },
    // Market totals are not per instrument.
    cell: ({ row }) =>
      row.original.data_kind === "institutional_flow_summary"
        ? "—"
        : row.original.coverage.instrument_count.toLocaleString(),
  },
  {
    accessorKey: "operation_id",
    header: "API 端點",
    meta: { minWidth: 220, mobileWide: true },
    cell: ({ row }) => (
      <div>
        <code className="text-xs">
          {OPERATION_PATHS[row.original.operation_id] ?? "—"}
        </code>
        <div className="text-xs text-muted">{row.original.operation_id}</div>
      </div>
    ),
  },
]

/** The stored date range of each active dataset, by market and dataset. */
export function DatasetsPanel({ active }: { active: boolean }) {
  const [market, setMarket] = useState(ALL)
  const [dataset, setDataset] = useState(ALL)
  const query = useQuery({
    queryKey: ["lookup", "datasets"],
    queryFn: ({ signal }) => loadDatasets(signal),
    enabled: active,
  })
  const datasets = useMemo(
    () =>
      [...(query.data ?? [])].sort(
        (a, b) =>
          a.market.localeCompare(b.market) ||
          a.dataset_key.localeCompare(b.dataset_key)
      ),
    [query.data]
  )
  const markets = [...new Set(datasets.map(item => item.market))]
  const inMarket = datasets.filter(
    item => market === ALL || item.market === market
  )
  const rows = inMarket.filter(
    item => dataset === ALL || item.dataset_key === dataset
  )

  return (
    <Card className="gap-0 py-0">
      <CardContent className="space-y-3 p-3 sm:p-4">
        <div className="grid grid-cols-[1fr_2fr] items-end gap-3 sm:grid-cols-[10rem_minmax(0,22rem)_auto]">
          <FilterSelect
            id="lookup-dataset-market"
            label="市場"
            value={market}
            options={markets.map(value => ({ value, label: value }))}
            onChange={value => {
              setMarket(value)
              setDataset(ALL)
            }}
          />
          <FilterSelect
            id="lookup-dataset-key"
            label="資料集"
            value={dataset}
            options={inMarket.map(item => ({
              value: item.dataset_key,
              label: datasetLabel(item.dataset_key),
              content: <DatasetLabel datasetKey={item.dataset_key} />,
            }))}
            onChange={setDataset}
          />
          <Button
            className="col-span-2 h-9 justify-self-end max-sm:disabled:hidden sm:col-auto sm:justify-self-start"
            variant="ghost"
            disabled={market === ALL && dataset === ALL}
            onClick={() => {
              setMarket(ALL)
              setDataset(ALL)
            }}
          >
            清除條件
          </Button>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line pt-3 text-sm">
          <strong className="font-semibold">
            {query.data ? `共 ${rows.length} 個資料集` : "資料集"}
          </strong>
          <span className="text-xs text-muted">
            交易日採交易所當地日期，涵蓋所有標的。最早日期會隨回補更新。
          </span>
        </div>
        {query.isError && query.data && (
          <Alert variant="destructive">
            <AlertTitle>更新失敗，保留上次資料</AlertTitle>
            <AlertDescription>
              <Button
                variant="outline"
                size="sm"
                onClick={() => void query.refetch()}
              >
                重試
              </Button>
            </AlertDescription>
          </Alert>
        )}
        {query.isPending ? (
          <div role="status" aria-live="polite" className="space-y-2">
            <span className="sr-only">正在載入資料集</span>
            {Array.from({ length: 6 }, (_, index) => (
              <Skeleton key={index} className="h-9 w-full" />
            ))}
          </div>
        ) : query.isError && !query.data ? (
          <Alert variant="destructive">
            <Database />
            <AlertTitle>無法載入資料集</AlertTitle>
            <AlertDescription className="space-y-3">
              <p>{query.error.message}</p>
              <Button
                type="button"
                variant="outline"
                onClick={() => void query.refetch()}
              >
                <RefreshCw />
                重新載入
              </Button>
            </AlertDescription>
          </Alert>
        ) : (
          <DataTable
            stackOnMobile
            fillAvailableWidth
            ariaLabel="資料集時間範圍"
            caption="資料集時間範圍"
            columns={columns}
            data={rows}
            emptyState="沒有符合條件的資料集。"
            getRowId={row => row.dataset_key}
            isRefreshing={query.isFetching}
            refreshingState={null}
            tableClassName="min-w-[860px]"
          />
        )}
      </CardContent>
    </Card>
  )
}
