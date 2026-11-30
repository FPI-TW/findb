import { useQuery } from "@tanstack/react-query"
import type { ColumnDef } from "@tanstack/react-table"
import { Clipboard, Database, RefreshCw, Search } from "lucide-react"
import { useMemo } from "react"

import { DataTable } from "../../components/data-table"
import { Alert, AlertDescription, AlertTitle } from "../../components/ui/alert"
import { Button } from "../../components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "../../components/ui/card"
import { Input } from "../../components/ui/input"
import { Skeleton } from "../../components/ui/skeleton"
import { loadFlowCodes } from "./data"
import type { FlowRow } from "./types"

const CODE_PATTERN = /^[0-9A-Z]{4,6}$/

/** Upper-cased listed codes, or the reason the input cannot be queried. */
export function parseFlowCodes(text: string): {
  codes: string[]
  problem: string | null
} {
  const codes = text
    .normalize("NFKC")
    .split(/[\s,，]+/)
    .map(code => code.trim().toUpperCase())
    .filter(Boolean)
  if (codes.length > 50) return { codes, problem: "一次最多 50 個代號。" }
  const invalid = codes.find(code => !CODE_PATTERN.test(code))
  if (invalid)
    return { codes, problem: `「${invalid}」不是 4 到 6 碼的英數代號。` }
  return { codes, problem: null }
}

/**
 * Listed codes in the TW three institutional investors tables, warrants
 * included, which FinDB may hold no instrument for.
 */
export function FlowCodesPanel({
  active,
  query,
  input,
  onInputChange,
  onCopy,
}: {
  active: boolean
  query: string
  input: string
  onInputChange: (value: string) => void
  onCopy: (value: string, label: string) => void
}) {
  const { codes, problem } = parseFlowCodes(query)
  const symbols = codes.join(",")
  const enabled = active && symbols !== "" && problem === null
  const latestQuery = useQuery({
    queryKey: ["lookup", "flow-codes", "latest", symbols],
    queryFn: ({ signal }) => loadFlowCodes(symbols, "desc", 20, signal),
    enabled,
  })
  const firstQuery = useQuery({
    queryKey: ["lookup", "flow-codes", "first", symbols],
    queryFn: ({ signal }) => loadFlowCodes(symbols, "asc", 1, signal),
    enabled,
  })
  const columns = useMemo<ColumnDef<FlowRow, unknown>[]>(
    () => [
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
        accessorKey: "symbol",
        header: "代號",
        cell: ({ row }) => (
          <button
            type="button"
            className="inline-flex items-center gap-1 font-mono font-semibold text-accent hover:underline"
            aria-label={`複製 ${row.original.symbol}`}
            title={`複製 ${row.original.symbol}`}
            onClick={() => onCopy(row.original.symbol, "代號")}
          >
            {row.original.symbol}
            <Clipboard size={13} aria-hidden />
          </button>
        ),
      },
      {
        accessorKey: "name",
        header: "名稱",
        meta: { minWidth: 140 },
        cell: ({ row }) => row.original.name ?? "—",
      },
      {
        id: "instrument",
        header: "FinDB 標的",
        cell: ({ row }) => {
          const instrument = row.original.instrument
          return instrument ? (
            <span className="font-mono">
              {instrument.market}:{instrument.symbol}
            </span>
          ) : (
            <span className="text-muted">無（用 symbols 查詢）</span>
          )
        },
      },
      {
        accessorKey: "total_net",
        header: "三大法人買賣超（股）",
        meta: { align: "right" },
        cell: ({ row }) => row.original.total_net.toLocaleString(),
      },
    ],
    [onCopy]
  )

  const rows = latestQuery.data ?? []
  const firstDate = firstQuery.data?.[0]?.trade_date
  const error = latestQuery.error ?? firstQuery.error

  return (
    <Card className="gap-0 py-0">
      <CardHeader className="border-b border-line px-4 py-4 sm:px-5">
        <CardTitle>三大法人代碼</CardTitle>
        <CardDescription className="mt-1">
          查詢代號是否出現在 TWSE／TPEx 三大法人個股表，包含 FinDB
          沒有標的的權證。有 FinDB 標的的代號可用 <code>instruments</code>{" "}
          查詢，其餘用 <code>/institutional-flows</code> 的 <code>symbols</code>
          。
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4 px-4 py-4 sm:px-5">
        <div className="relative">
          <Search
            className="pointer-events-none absolute top-2.5 left-3 text-muted"
            size={18}
            aria-hidden
          />
          <Input
            className="pl-10"
            type="search"
            value={input}
            placeholder="代號，可用逗號分隔多個，例如 2330, 030001"
            aria-label="三大法人代號"
            onChange={event => onInputChange(event.target.value)}
          />
        </div>
        {symbols === "" ? (
          <p className="text-sm text-muted">輸入代號後顯示最近 20 筆資料。</p>
        ) : problem ? (
          <p className="text-sm text-danger" role="alert">
            {problem}
          </p>
        ) : latestQuery.isPending ? (
          <div role="status" aria-live="polite" className="space-y-2">
            <span className="sr-only">正在查詢三大法人資料</span>
            <Skeleton className="h-9 w-full" />
            <Skeleton className="h-9 w-full" />
          </div>
        ) : error ? (
          <Alert variant="destructive">
            <Database />
            <AlertTitle>無法查詢三大法人資料</AlertTitle>
            <AlertDescription className="space-y-3">
              <p>{error.message}</p>
              <Button
                type="button"
                variant="outline"
                onClick={() => {
                  void latestQuery.refetch()
                  void firstQuery.refetch()
                }}
              >
                <RefreshCw />
                重新載入
              </Button>
            </AlertDescription>
          </Alert>
        ) : (
          <>
            <p className="text-sm">
              資料範圍：
              <span className="font-mono">
                {rows.length
                  ? `${firstDate ?? "…"} ～ ${rows[0]?.trade_date}`
                  : "—"}
              </span>
            </p>
            <DataTable
              ariaLabel="三大法人代號查詢結果"
              caption="三大法人代號查詢結果"
              columns={columns}
              data={rows}
              emptyState="三大法人個股表沒有這些代號。"
              getRowId={row => `${row.trade_date}-${row.board}-${row.symbol}`}
              isRefreshing={latestQuery.isFetching}
              refreshingState={null}
              tableClassName="min-w-[760px]"
            />
          </>
        )}
      </CardContent>
    </Card>
  )
}
