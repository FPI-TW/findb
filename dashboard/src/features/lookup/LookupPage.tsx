import { useQuery } from "@tanstack/react-query"
import {
  Clipboard,
  ChevronRight,
  Database,
  Download,
  RefreshCw,
  Search,
  SlidersHorizontal,
} from "lucide-react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import {
  functionalUpdate,
  type ColumnDef,
  type OnChangeFn,
  type PaginationState,
  type SortingState,
} from "@tanstack/react-table"

import { DataTable } from "../../components/data-table"
import { OperationsTabs } from "../../components/OperationsTabs"
import { Alert, AlertDescription, AlertTitle } from "../../components/ui/alert"
import { Badge } from "../../components/ui/badge"
import { Button } from "../../components/ui/button"
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "../../components/ui/card"
import { Input } from "../../components/ui/input"
import { Label } from "../../components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "../../components/ui/select"
import { Skeleton } from "../../components/ui/skeleton"
import { assetClassLabel } from "../../lib/vocabulary"
import { LOOKUP_COLUMNS, LOOKUP_STORAGE_KEY, PAGE_SIZES } from "./config"
import { loadAllLookupItems, loadLookupPage } from "./data"
import { DetailDrawer } from "./DetailDrawer"
import { DatasetsPanel } from "./DatasetsPanel"
import { IndexesPanel } from "./IndexesPanel"
import type {
  DatasetKey,
  LookupItem,
  LookupResponse,
  LookupSearch,
} from "./types"
import { apiSymbol, buildCsv, formatCell, nextDatasetSearch } from "./utils"

type PersistedPreferences = Partial<Record<DatasetKey, Partial<LookupSearch>>>

const LOOKUP_TABS = [
  { value: "datasets", label: "資料集時間範圍" },
  { value: "instruments", label: "標的" },
  { value: "indexes", label: "恆生指數成分股" },
] as const satisfies readonly { value: DatasetKey; label: string }[]

function readPreferences(): PersistedPreferences {
  try {
    const stored = window.localStorage.getItem(LOOKUP_STORAGE_KEY)
    return stored ? (JSON.parse(stored) as PersistedPreferences) : {}
  } catch {
    return {}
  }
}

function savePreferences(search: LookupSearch) {
  try {
    const preferences = readPreferences()
    preferences[search.ds] = {
      m: search.m,
      ac: search.ac,
      st: search.st,
      sb: search.sb,
      sd: search.sd,
      ps: search.ps,
    }
    window.localStorage.setItem(LOOKUP_STORAGE_KEY, JSON.stringify(preferences))
  } catch {
    // Preferences are optional when storage is disabled.
  }
}

function LookupLoading() {
  return (
    <Card role="status" aria-live="polite">
      <span className="sr-only">正在載入金融商品</span>
      <CardHeader>
        <Skeleton className="h-5 w-40" />
        <Skeleton className="h-4 w-72 max-w-full" />
      </CardHeader>
      <CardContent className="space-y-3">
        <Skeleton className="h-10 w-full" />
        {Array.from({ length: 6 }, (_, index) => (
          <Skeleton key={index} className="h-9 w-full" />
        ))}
      </CardContent>
    </Card>
  )
}

function SelectField({
  id,
  label,
  value,
  options,
  optionLabel = option => option,
  onChange,
}: {
  id: string
  label: string
  value: string
  options: string[]
  optionLabel?: (option: string) => string
  onChange: (value: string) => void
}) {
  return (
    <div className="min-w-0 space-y-1.5">
      <Label htmlFor={id}>{label}</Label>
      <Select value={value} onValueChange={onChange}>
        <SelectTrigger id={id} size="sm">
          <SelectValue>
            {value === "ALL" ? "全部" : optionLabel(value)}
          </SelectValue>
        </SelectTrigger>
        <SelectContent>
          <SelectItem value="ALL">全部</SelectItem>
          {options.map(option => (
            <SelectItem key={option} value={option}>
              {optionLabel(option)}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  )
}

export function LookupPage({
  search,
  updateSearch,
}: {
  search: LookupSearch
  updateSearch: (next: LookupSearch) => void
}) {
  const [exporting, setExporting] = useState(false)
  const [queryInput, setQueryInput] = useState(search.q)
  const [announcement, setAnnouncement] = useState("")
  const restoredPreferences = useRef(false)

  // Opening a drawer must not replace the list or unmount the focused trigger.
  const { ds, q, m, ac, st, sb, sd, ps, p } = search
  const listSearch = useMemo(
    () => ({ ds, q, m, ac, st, sb, sd, ps, p, id: "" }),
    [ds, q, m, ac, st, sb, sd, ps, p]
  )
  const lookupQuery = useQuery({
    // The detail drawer uses the page already fetched. Its id is not an API filter.
    queryKey: ["lookup", listSearch],
    queryFn: ({ signal }) => loadLookupPage(listSearch, signal),
    enabled: search.ds === "instruments",
  })

  useEffect(() => {
    if (restoredPreferences.current) return
    restoredPreferences.current = true
    if (window.location.search !== "") return
    const stored = readPreferences()[search.ds]
    if (stored) updateSearch(nextDatasetSearch(search.ds, stored))
  }, [search.ds, updateSearch])

  useEffect(() => {
    setQueryInput(search.q)
  }, [search.q])

  useEffect(() => {
    const timer = window.setTimeout(() => {
      if (queryInput !== search.q) {
        updateSearch({ ...search, q: queryInput, p: 1, id: "" })
      }
    }, 200)
    return () => window.clearTimeout(timer)
  }, [queryInput, search, updateSearch])

  useEffect(() => {
    savePreferences(search)
  }, [search])

  useEffect(() => {
    if (!announcement) return
    const timer = window.setTimeout(() => setAnnouncement(""), 1800)
    return () => window.clearTimeout(timer)
  }, [announcement])

  useEffect(() => {
    if (!lookupQuery.data) return
    const lastPage = Math.max(lookupQuery.data.pagination.total_pages, 1)
    if (search.p > lastPage) {
      updateSearch({ ...search, p: lastPage, id: "" })
    }
  }, [lookupQuery.data, search, updateSearch])

  const response = lookupQuery.data as LookupResponse | undefined
  const items = (response?.data ?? []) as LookupItem[]
  const totalPages = Math.max(1, response?.pagination.total_pages ?? 1)
  const currentPage = Math.min(search.p, totalPages)
  const selectedItem =
    items.find(item => {
      return item.instrument_id === search.id
    }) ?? null

  const currentSorting: SortingState = [
    { id: search.sb, desc: search.sd === "desc" },
  ]

  const tableColumns = useMemo<ColumnDef<LookupItem, unknown>[]>(() => {
    const dataColumns = LOOKUP_COLUMNS.map(column => ({
      id: column.key,
      accessorFn: (item: LookupItem) =>
        (item as unknown as Record<string, unknown>)[column.key],
      header: {
        market: "市場",
        symbol: "代號",
        name: "名稱",
        asset_class: "類別",
        currency: "幣別",
        eod_first_date: "日 K 起日",
        eod_latest_date: "日 K 最新",
        eod_latest_close: "收盤價",
        intraday_first_date: "盤中起日",
        intraday_latest_date: "盤中最新",
        status: "狀態",
      }[column.key],
      enableSorting: column.sortable !== false,
      meta: {
        ...(column.key === "market"
          ? { width: 76 }
          : column.key === "symbol"
            ? { width: 108 }
            : { minWidth: column.key === "name" ? 140 : 104 }),
        ...(column.type === "number" ? { align: "right" as const } : {}),
      },
      cell: ({ row }: { row: { original: LookupItem } }) => {
        const copyColumn = column.key === "symbol"
        const copyValue = apiSymbol(row.original)
        const value = formatCell(row.original, column)
        if (copyColumn) {
          return (
            <button
              type="button"
              className="inline-flex min-h-8 items-center gap-1 font-semibold text-accent hover:underline pointer-coarse:min-h-11"
              aria-label={`複製 ${String(copyValue ?? "")}`}
              title={`複製 ${String(copyValue ?? "")}`}
              onClick={() => void copyIdentifier(copyValue, "MARKET:SYMBOL")}
            >
              {value}
              <Clipboard size={13} aria-hidden />
            </button>
          )
        }
        return column.type === "status" ? (
          <Badge variant={value === "active" ? "success" : "secondary"}>
            {value}
          </Badge>
        ) : (
          value
        )
      },
    }))

    return [
      ...dataColumns,
      {
        id: "detail",
        header: "詳細",
        enableSorting: false,
        meta: { width: 60, pin: "right", align: "center" },
        cell: ({ row }: { row: { original: LookupItem } }) => {
          const id = row.original.instrument_id
          const title = row.original.symbol || id
          return (
            <Button
              type="button"
              size="icon-sm"
              variant="ghost"
              // Sits on the row's first text line, like the other cells.
              className="-my-1"
              aria-label={`查看 ${title} 詳情`}
              title={`查看 ${title} 詳情`}
              onClick={() => updateSearch({ ...listSearch, id })}
            >
              <ChevronRight aria-hidden="true" />
            </Button>
          )
        },
      },
    ]
  }, [listSearch, updateSearch])

  const handleSortingChange: OnChangeFn<SortingState> = nextOrUpdater => {
    const next = functionalUpdate(nextOrUpdater, currentSorting)
    const first = next[0] ?? { id: search.sb, desc: false }
    if (
      !LOOKUP_COLUMNS.some(
        column => column.key === first.id && column.sortable !== false
      )
    )
      return
    updateSearch({
      ...search,
      sb: first.id as LookupSearch["sb"],
      sd: first.desc ? "desc" : "asc",
      p: 1,
      id: "",
    })
  }

  const handlePaginationChange: OnChangeFn<PaginationState> = nextOrUpdater => {
    const currentPagination = {
      pageIndex: currentPage - 1,
      pageSize: search.ps,
    }
    const next = functionalUpdate(nextOrUpdater, currentPagination)
    const pageSize = PAGE_SIZES.includes(
      next.pageSize as (typeof PAGE_SIZES)[number]
    )
      ? next.pageSize
      : search.ps
    updateSearch({
      ...search,
      p: next.pageSize === search.ps ? next.pageIndex + 1 : 1,
      ps: pageSize,
      id: "",
    })
  }

  function patchSearch(patch: Partial<LookupSearch>) {
    updateSearch({ ...search, ...patch })
  }

  function clearFilters() {
    updateSearch(
      nextDatasetSearch(search.ds, {
        ps: search.ps,
        st: "active",
      })
    )
    setQueryInput("")
  }

  async function exportCsv() {
    setExporting(true)
    try {
      const allItems = await loadAllLookupItems(search)
      const csv = buildCsv(allItems, LOOKUP_COLUMNS)
      const url = URL.createObjectURL(
        new Blob([csv], { type: "text/csv;charset=utf-8" })
      )
      const anchor = document.createElement("a")
      anchor.href = url
      anchor.download = `findb-${search.ds}-${new Date()
        .toISOString()
        .slice(0, 10)
        .replaceAll("-", "")}.csv`
      anchor.click()
      URL.revokeObjectURL(url)
      setAnnouncement(`已匯出 ${allItems.length.toLocaleString()} 筆資料`)
    } catch (reason) {
      setAnnouncement(reason instanceof Error ? reason.message : "無法匯出 CSV")
    } finally {
      setExporting(false)
    }
  }

  const copyIdentifier = useCallback(async (value: unknown, label: string) => {
    try {
      await navigator.clipboard.writeText(String(value ?? ""))
      setAnnouncement(`${label}已複製`)
    } catch {
      setAnnouncement("無法存取剪貼簿")
    }
  }, [])
  const copyCode = useCallback(
    (value: string, label: string) => void copyIdentifier(value, label),
    [copyIdentifier]
  )

  function selectTab(ds: DatasetKey) {
    if (ds === search.ds) return
    updateSearch(nextDatasetSearch(ds, readPreferences()[ds]))
    setQueryInput("")
  }

  const facets = response?.facets
  const markets = facets?.markets ?? []
  const secondaryOptions = facets?.asset_classes ?? []
  const tertiaryOptions = facets?.statuses ?? []
  const totalRecords = response?.pagination.total_records ?? 0
  const filtersDirty =
    search.q !== "" ||
    search.m !== "ALL" ||
    search.ac !== "ALL" ||
    search.st !== "active"

  const queryError = lookupQuery.error
  const hasResponse = response !== undefined
  const initialLoading = lookupQuery.isPending && !hasResponse
  const refreshing = lookupQuery.isFetching && hasResponse
  const errorMessage =
    queryError instanceof Error ? queryError.message : "無法載入查詢資料。"

  return (
    <main className="mx-auto w-full max-w-screen-2xl min-w-0 flex-1 space-y-3 px-3 py-5 sm:px-5">
      <h1 className="text-2xl font-semibold tracking-tight">金融商品查詢</h1>
      <OperationsTabs
        label="查詢類別"
        tabs={LOOKUP_TABS}
        selected={search.ds}
        onChange={selectTab}
      >
        {tab =>
          tab !== search.ds ? null : tab === "indexes" ? (
            <IndexesPanel active onCopy={copyCode} />
          ) : tab === "datasets" ? (
            <DatasetsPanel active />
          ) : (
            <div className="space-y-3">
              <Card className="gap-2 p-3 sm:p-4">
                <div className="relative">
                  <Search
                    className="pointer-events-none absolute top-2.5 left-3 text-muted"
                    size={18}
                    aria-hidden
                  />
                  <Input
                    className="pl-10"
                    type="search"
                    value={queryInput}
                    placeholder="標的名稱、Symbol、Instrument ID…"
                    aria-label="搜尋"
                    onChange={event => setQueryInput(event.target.value)}
                  />
                </div>
                <div className="grid grid-cols-2 gap-3 sm:grid-cols-[1fr_1fr_1fr_auto]">
                  <SelectField
                    id="lookup-market"
                    label="市場"
                    value={search.m}
                    options={markets}
                    onChange={m => patchSearch({ m, p: 1, id: "" })}
                  />
                  <SelectField
                    id="lookup-secondary"
                    label="類別"
                    value={search.ac}
                    options={secondaryOptions}
                    optionLabel={assetClassLabel}
                    onChange={value => patchSearch({ ac: value, p: 1, id: "" })}
                  />
                  <SelectField
                    id="lookup-tertiary"
                    label="狀態"
                    value={search.st}
                    options={tertiaryOptions}
                    onChange={value => patchSearch({ st: value, p: 1, id: "" })}
                  />
                  <div className="flex items-end">
                    <Button
                      className="w-full"
                      type="button"
                      variant="outline"
                      disabled={!filtersDirty}
                      onClick={clearFilters}
                    >
                      <SlidersHorizontal />
                      清除條件
                    </Button>
                  </div>
                </div>
              </Card>

              {queryError && hasResponse && (
                <Alert variant="destructive">
                  <Database />
                  <AlertTitle>更新查詢結果失敗</AlertTitle>
                  <AlertDescription className="flex flex-wrap items-center justify-between gap-3">
                    <span>{errorMessage}</span>
                    <Button
                      type="button"
                      variant="outline"
                      onClick={() => void lookupQuery.refetch()}
                    >
                      <RefreshCw />
                      重新載入
                    </Button>
                  </AlertDescription>
                </Alert>
              )}

              {initialLoading ? (
                <LookupLoading />
              ) : queryError && !hasResponse ? (
                <Alert variant="destructive">
                  <Database />
                  <AlertTitle>無法載入查詢資料</AlertTitle>
                  <AlertDescription className="space-y-3">
                    <p>{errorMessage}</p>
                    <Button
                      type="button"
                      variant="outline"
                      onClick={() => void lookupQuery.refetch()}
                    >
                      <RefreshCw />
                      重新載入
                    </Button>
                  </AlertDescription>
                </Alert>
              ) : (
                <Card className="gap-0 py-0">
                  <CardHeader className="px-3 py-3 sm:px-4">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div>
                        <CardTitle>
                          {totalRecords.toLocaleString()} 筆符合條件
                        </CardTitle>
                        <p className="mt-1 text-xs text-muted">
                          僅列出有效資料集範圍內的商品
                        </p>
                      </div>
                      <div className="flex flex-wrap items-center gap-2">
                        {refreshing && (
                          <Badge variant="outline" aria-live="polite">
                            更新中
                          </Badge>
                        )}
                        <Button
                          type="button"
                          variant="outline"
                          disabled={totalRecords === 0 || exporting}
                          onClick={() => void exportCsv()}
                        >
                          <Download />
                          {exporting ? "匯出中…" : "匯出 CSV"}
                        </Button>
                      </div>
                    </div>
                  </CardHeader>
                  <CardContent className="px-3 pb-3 sm:px-4">
                    <DataTable
                      ariaLabel="金融商品查詢結果"
                      caption="金融商品查詢結果"
                      columns={tableColumns}
                      data={items}
                      emptyState={
                        <div className="grid min-h-64 place-items-center px-5 text-center">
                          <div>
                            <Database
                              className="mx-auto text-muted"
                              aria-hidden
                            />
                            <p className="mt-3 font-medium">
                              沒有符合條件的標的
                            </p>
                            {filtersDirty && (
                              <Button
                                className="mt-3"
                                type="button"
                                variant="outline"
                                onClick={clearFilters}
                              >
                                清除條件
                              </Button>
                            )}
                          </div>
                        </div>
                      }
                      getRowId={item => item.instrument_id}
                      isRefreshing={refreshing}
                      refreshingState={null}
                      manualPagination
                      manualSorting
                      onPaginationChange={handlePaginationChange}
                      onSortingChange={handleSortingChange}
                      pageCount={totalPages}
                      pageSizeOptions={[...PAGE_SIZES]}
                      pagination={{
                        pageIndex: currentPage - 1,
                        pageSize: search.ps,
                      }}
                      rowCount={totalRecords}
                      sorting={currentSorting}
                      tableClassName="min-w-[900px]"
                    />
                  </CardContent>
                </Card>
              )}
            </div>
          )
        }
      </OperationsTabs>

      <div
        className="pointer-events-none fixed right-4 bottom-4 z-60 min-h-10 rounded-lg bg-ink px-4 py-2.5 text-sm text-surface shadow-lg empty:hidden"
        role="status"
        aria-live="polite"
      >
        {announcement}
      </div>

      <DetailDrawer
        key={search.id || "closed"}
        item={selectedItem}
        onClose={() => patchSearch({ id: "" })}
        onCopied={setAnnouncement}
      />
    </main>
  )
}
