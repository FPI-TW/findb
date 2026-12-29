import { useQuery } from "@tanstack/react-query"
import type { ColumnDef } from "@tanstack/react-table"
import { Clipboard, Database, RefreshCw } from "lucide-react"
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
import { Skeleton } from "../../components/ui/skeleton"
import { loadIndexes } from "./data"
import type { IndexDefinition } from "./types"

function CopyCode({
  value,
  label,
  onCopy,
}: {
  value: string
  label: string
  onCopy: (value: string, label: string) => void
}) {
  return (
    <button
      type="button"
      className="inline-flex items-center gap-1 font-mono font-semibold text-accent hover:underline"
      aria-label={`複製 ${value}`}
      title={`複製 ${value}`}
      onClick={() => onCopy(value, label)}
    >
      {value}
      <Clipboard size={13} aria-hidden />
    </button>
  )
}

/** HSIL index codes and HSICS industry codes for the index endpoints. */
export function IndexesPanel({
  active,
  onCopy,
}: {
  active: boolean
  onCopy: (value: string, label: string) => void
}) {
  const query = useQuery({
    queryKey: ["lookup", "indexes"],
    queryFn: ({ signal }) => loadIndexes(signal),
    enabled: active,
  })
  const columns = useMemo<ColumnDef<IndexDefinition, unknown>[]>(
    () => [
      {
        accessorKey: "code",
        header: "指數代碼",
        meta: { minWidth: 120 },
        cell: ({ row }) => (
          <CopyCode
            value={row.original.code}
            label="指數代碼"
            onCopy={onCopy}
          />
        ),
      },
      {
        id: "name",
        header: "名稱",
        meta: { minWidth: 220, wrap: true },
        cell: ({ row }) => (
          <div>
            <div>{row.original.name_zh ?? row.original.name_en}</div>
            {row.original.name_zh && (
              <div className="text-xs text-muted">{row.original.name_en}</div>
            )}
          </div>
        ),
      },
      {
        accessorKey: "parent_code",
        header: "上層指數",
        cell: ({ row }) => (
          <span className="font-mono">{row.original.parent_code ?? "—"}</span>
        ),
      },
      {
        id: "industry",
        header: "HSICS 行業代碼",
        meta: { minWidth: 160, mobileWide: true },
        cell: ({ row }) => {
          const industry = row.original.classification
          if (!industry) return "—"
          return (
            <span className="inline-flex items-center gap-2">
              <CopyCode
                value={industry.code}
                label="行業代碼"
                onCopy={onCopy}
              />
              <span>{industry.name_zh ?? industry.name_en}</span>
            </span>
          )
        },
      },
      {
        accessorKey: "constituent_count",
        header: "成分股數",
        meta: { align: "right" },
        cell: ({ row }) => row.original.constituent_count.toLocaleString(),
      },
      {
        accessorKey: "history_start",
        header: "歷史起日",
        cell: ({ row }) => row.original.history_start ?? "—",
      },
      {
        accessorKey: "latest_report_date",
        header: "最新報告日",
        cell: ({ row }) => row.original.latest_report_date ?? "—",
      },
    ],
    [onCopy]
  )

  return (
    <Card className="gap-0 py-0">
      <CardHeader className="border-b border-line p-3 sm:p-4">
        <CardTitle>
          指數清單 {query.data ? ` · ${query.data.length} 筆` : ""}
        </CardTitle>
        <details className="text-sm text-muted">
          <summary className="cursor-pointer text-accent">如何使用代碼</summary>
          <CardDescription className="mt-1 space-y-1">
            <span className="block">
              指數代碼用於 <code>/indexes/{"{code}"}/constituents</code> 與{" "}
              <code>/indexes/{"{code}"}/changes</code>
              ；成分股查詢日期不得早於歷史起日。
            </span>
            <span className="block">
              HSICS 行業代碼用於 <code>/classifications/hsics</code> 的{" "}
              <code>industry</code>。
            </span>
          </CardDescription>
        </details>
      </CardHeader>
      <CardContent className="p-3 sm:p-4">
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
            <span className="sr-only">正在載入指數清單</span>
            {Array.from({ length: 6 }, (_, index) => (
              <Skeleton key={index} className="h-9 w-full" />
            ))}
          </div>
        ) : query.isError && !query.data ? (
          <Alert variant="destructive">
            <Database />
            <AlertTitle>無法載入指數清單</AlertTitle>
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
            ariaLabel="恆生指數成分股"
            caption="恆生指數成分股"
            columns={columns}
            data={query.data}
            emptyState="目前沒有已儲存的指數。"
            getRowId={row => row.code}
            isRefreshing={query.isFetching}
            refreshingState={null}
            tableClassName="min-w-[900px]"
          />
        )}
      </CardContent>
    </Card>
  )
}
