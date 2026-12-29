import type { ColumnDef, PaginationState } from "@tanstack/react-table"
import { AlertTriangle, ArrowRight, CheckCircle2, Clock3 } from "lucide-react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { useServerFn } from "@tanstack/react-start"

import { DatasetLabel } from "../../components/DatasetLabel"
import { DataTable } from "../../components/data-table"
import { Alert, AlertDescription, AlertTitle } from "../../components/ui/alert"
import { Badge } from "../../components/ui/badge"
import { Button } from "../../components/ui/button"
import { Input } from "../../components/ui/input"
import { Label } from "../../components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "../../components/ui/select"
import type { HistoricalBackfill, MissingDelivery } from "../../lib/admin-api"
import { loadHistoricalBackfillItems } from "../../lib/admin.functions"
import { useProtectedQueryScope } from "../../components/ProtectedQueryScope"
import type { AdminRole } from "../../lib/admin-governance-api"
import {
  cancelHistoricalBackfill,
  createHistoricalBackfill,
  previewHistoricalBackfill,
} from "../../lib/admin.functions"
import { formatDate, Panel } from "./operations.shared"
import {
  deliveriesSearchSchema,
  type DeliveriesPageSearch,
} from "./operations.search"
import { useDeliveryResource } from "./delivery.queries"
import {
  manualQueryOptions,
  useOperationsRefresh,
  useRegisterOperationsQuery,
} from "../../components/OperationsRefresh"
import { QueryStatus } from "../../components/AsyncState"
import { datasetLabel } from "../../lib/vocabulary"
import {
  DAILY_SELECTION_DATASETS,
  INTRADAY_DATASETS,
  SYMBOL_SELECTION_DATASETS,
} from "../../lib/generated/provider-catalog"
import { backfillSymbolsError, parseBackfillSymbols } from "./backfill-symbols"

export type DeliveriesSearchUpdate =
  | DeliveriesPageSearch
  | ((previous: DeliveriesPageSearch) => DeliveriesPageSearch)

const backfillScopeReasonLabels: Record<string, string> = {
  date_order_invalid: "結束日期不可早於起始日期",
  outside_latest_31_days: "日期範圍必須在最近 31 天內，且不可晚於今日",
  dataset_inactive: "資料集尚未啟用",
  provider_dataset_unsupported: "供應商不支援此資料集的歷史回補",
  provider_scope_inactive: "供應商與資料集的回補範圍尚未啟用",
  calendar_unpublished: "範圍內有日期還沒有已發布的交易所日曆",
  symbols_unsupported: "這個資料集不能指定代號",
  symbols_required: "指定代號時請至少填入一個代號",
  gaps_unsupported: "這個資料集的成員來自當日報表，一律整份回補",
  full_refetch_unsupported: "此資料集不能全部重抓",
  month_unsupported: "只有盤中資料集可以整月回補",
  month_range_invalid: "整月回補必須從月初到月底",
  month_not_finished: "整月回補只能選已結束的月份",
  month_span_exceeds_60: "整月回補一次最多 60 個月",
  universe_unpublished: "這個資料集還沒有發布的名單",
  symbols_not_listed: "指定的代號不在目前的名單中",
  symbols_exceed_limit: "代號最多 200 個",
}

// How a request backfills: each trading date, or whole months of an intraday
// feed written straight into month objects (#731).
type BackfillGranularity = "date" | "month"
const granularityLabels: Record<BackfillGranularity, string> = {
  date: "逐日回補",
  month: "整月大量回補",
}

/** The first day of a `YYYY-MM` month. */
export function monthStartDate(month: string) {
  return `${month}-01`
}

/** The last day of a `YYYY-MM` month. */
export function monthEndDate(month: string) {
  const [year, value] = month.split("-").map(Number)
  const last = new Date(Date.UTC(year ?? 0, value ?? 0, 0)).getUTCDate()
  return `${month}-${String(last).padStart(2, "0")}`
}

// Which members each date of a member-selecting feed fetches (#731, #827).
type BackfillMemberMode = "gaps" | "symbols" | "all"
const memberModeLabels: Record<BackfillMemberMode, string> = {
  gaps: "只補缺口",
  symbols: "指定代號",
  all: "全部重抓",
}

function formatBackfillScopeReason(reason: string | null) {
  const code = reason ?? "unknown"
  return `${backfillScopeReasonLabels[code] ?? "未知錯誤"}(${code})`
}

function BackfillStepHeader({
  step,
  title,
  description,
  status,
}: {
  step: number
  title: string
  description: string
  status: "active" | "complete" | "pending"
}) {
  return (
    <div className="flex items-start gap-3">
      <span
        className={
          status === "complete"
            ? "inline-flex size-7 shrink-0 items-center justify-center rounded-full border border-accent/20 bg-accent-soft text-xs font-bold text-accent"
            : status === "active"
              ? "inline-flex size-7 shrink-0 items-center justify-center rounded-full bg-accent text-xs font-bold text-accent-ink"
              : "inline-flex size-7 shrink-0 items-center justify-center rounded-full border border-line bg-surface-soft text-xs font-bold text-muted"
        }
        aria-hidden="true"
      >
        {status === "complete" ? <CheckCircle2 size={15} /> : step}
      </span>
      <div>
        <h3 className="m-0 text-sm font-bold text-ink">{title}</h3>
        <p className="mt-1 mb-0 text-xs leading-relaxed text-muted">
          {description}
        </p>
      </div>
    </div>
  )
}

type BackfillItem = HistoricalBackfill["items"][number]
// What a backfill draft needs, from an alert or a completeness matrix cell.
export type BackfillSeed = Pick<
  MissingDelivery,
  "source" | "dataset_key" | "expected_data_date"
>

// A settled date's members that wrote no data, by the reason its evidence records.
export const memberReasonLabels: Record<string, string> = {
  split_unverified: "分割未核對",
  price_jump: "無分割的跳動",
  no_source_row: "來源沒有此標的",
  row_structure_invalid: "資料檢查未通過",
  no_data: "確認無資料",
  missing: "缺漏",
  mapping_gap: "供應商未收錄",
}

const backfillStatusLabels: Record<HistoricalBackfill["status"], string> = {
  queued: "排隊中",
  running: "執行中",
  completed: "已完成",
  partial: "部分完成",
  failed: "失敗",
  cancelled: "已取消",
}

function BackfillStatusBadge({
  status,
}: {
  status: HistoricalBackfill["status"]
}) {
  return (
    <Badge
      variant={
        status === "failed"
          ? "destructive"
          : status === "partial"
            ? "warning"
            : status === "completed"
              ? "secondary"
              : "outline"
      }
    >
      {backfillStatusLabels[status]}
    </Badge>
  )
}

function backfillItemStatusLabel(status: string) {
  if (status === "skipped_calendar") return "依設定略過"
  if (status === "skipped_no_members") return "沒有要抓的成員"
  if (status === "partial") return "部分完成，保留缺漏"
  return status
}

const backfillItemColumns: ColumnDef<BackfillItem, unknown>[] = [
  { accessorKey: "trade_date", header: "交易日", meta: { width: 120 } },
  {
    accessorKey: "status",
    header: "狀態",
    meta: { minWidth: 150 },
    cell: context => backfillItemStatusLabel(context.getValue<string>()),
  },
  {
    accessorKey: "run_id",
    header: "Run ID",
    meta: { minWidth: 300 },
    cell: context => (
      <span className="font-mono">{context.getValue<string>() ?? "—"}</span>
    ),
  },
  {
    id: "failure",
    header: "失敗原因",
    meta: { minWidth: 220, wrap: true },
    cell: ({ row }) =>
      row.original.failure_code || row.original.failure_message ? (
        <span className="text-danger">
          {[row.original.failure_code, row.original.failure_message]
            .filter(Boolean)
            .join(" · ")}
        </span>
      ) : (
        "—"
      ),
  },
  {
    id: "member_reasons",
    header: "未寫入的標的",
    meta: { minWidth: 220, wrap: true },
    cell: ({ row }) => {
      const reasons = Object.entries(row.original.member_reasons ?? {})
      return reasons.length ? (
        <span>
          {reasons
            .sort(([a], [b]) => a.localeCompare(b))
            .map(
              ([reason, count]) =>
                `${memberReasonLabels[reason] ?? reason} ${count}`
            )
            .join("、")}
        </span>
      ) : (
        "—"
      )
    },
  },
  {
    id: "unlisted",
    header: "清單外有資料",
    meta: { minWidth: 220, wrap: true },
    cell: ({ row }) =>
      row.original.unlisted_symbols?.length ? (
        <span className="break-all">
          {row.original.unlisted_symbols.length} 檔：
          {row.original.unlisted_symbols.join("、")}
        </span>
      ) : (
        "—"
      ),
  },
]

// A month backfill's item is one month, dated by its first day to fetch.
const monthItemColumns: ColumnDef<BackfillItem, unknown>[] = [
  {
    id: "month",
    header: "月份",
    meta: { width: 120 },
    cell: ({ row }) => row.original.trade_date.slice(0, 7),
  },
  ...backfillItemColumns.slice(1),
]

function BackfillItemsTable({
  active,
  requestId,
  month = false,
}: {
  active: boolean
  requestId: string
  month?: boolean
}) {
  // The list carries counts only; a request's dates load when its row opens.
  const load = useServerFn(loadHistoricalBackfillItems)
  const scope = useProtectedQueryScope()
  const queryKey = [
    "operations",
    "historical-backfill-items",
    scope,
    requestId,
  ] as const
  useRegisterOperationsQuery(queryKey, active)
  const items = useQuery({
    ...manualQueryOptions,
    enabled: active,
    queryKey,
    queryFn: () => load({ data: { requestId, page: 1, pageSize: 500 } }),
  })
  return (
    <div className="space-y-2">
      <QueryStatus
        hasData={items.data !== undefined}
        pending={items.isFetching}
        error={items.error}
        updatedAt={items.dataUpdatedAt}
        onRetry={() => void items.refetch({ cancelRefetch: false })}
        label="回補日期項目"
      />
      <DataTable
        ariaLabel="回補日期項目"
        columns={month ? monthItemColumns : backfillItemColumns}
        data={items.data?.data ?? []}
        getRowId={(item: BackfillItem) => item.item_id}
        isLoading={items.isPending}
        refreshingState={null}
        error={items.data === undefined ? items.error : undefined}
        errorState={null}
        emptyState="此請求沒有日期項目。"
        fillAvailableWidth
        viewportClassName="max-h-80"
      />
    </div>
  )
}

const baseBackfillColumns: ColumnDef<HistoricalBackfill, unknown>[] = [
  {
    id: "scope",
    header: "供應商／資料集",
    meta: { minWidth: 200, pin: "left" },
    cell: ({ row }) => (
      <DatasetLabel
        provider={row.original.provider}
        datasetKey={row.original.dataset_key}
      />
    ),
  },
  {
    id: "range",
    header: "日期範圍",
    meta: { minWidth: 210 },
    cell: ({ row }) =>
      row.original.granularity === "month"
        ? `${row.original.start_date.slice(0, 7)} – ${row.original.end_date.slice(0, 7)}（整月）`
        : `${row.original.start_date} – ${row.original.end_date}`,
  },
  {
    accessorKey: "status",
    header: "狀態",
    meta: { width: 100 },
    cell: context => (
      <BackfillStatusBadge
        status={context.getValue<HistoricalBackfill["status"]>()}
      />
    ),
  },
  {
    id: "progress",
    header: "進度",
    meta: { minWidth: 160 },
    cell: ({ row }) => {
      const counts = row.original.item_counts
      const total = Object.values(counts).reduce((sum, count) => sum + count, 0)
      const partial = counts.partial ?? 0
      return (
        <span>
          {counts.completed ?? 0}/{total} 完成
          {partial > 0 && (
            <span className="ml-2 text-muted">{partial} 日仍有缺漏</span>
          )}
        </span>
      )
    },
  },
  {
    accessorKey: "failure_code",
    header: "失敗代碼",
    meta: { minWidth: 140 },
    cell: context =>
      context.getValue<string | null>() ? (
        <span className="font-mono text-danger">
          {context.getValue<string>()}
        </span>
      ) : (
        "—"
      ),
  },
  {
    accessorKey: "created_at",
    header: "建立時間",
    meta: { minWidth: 170 },
    cell: context => formatDate(context.getValue<string>()),
  },
  {
    accessorKey: "created_by",
    header: "建立者",
    meta: { minWidth: 120 },
  },
]

export function HistoricalBackfillsPanel({
  search = deliveriesSearchSchema.parse({}),
  updateSearch = () => undefined,
  role = "viewer",
  active = true,
  seed,
}: {
  search?: DeliveriesPageSearch
  updateSearch?: (next: DeliveriesSearchUpdate) => void
  role?: AdminRole
  active?: boolean
  seed?: BackfillSeed | undefined
} = {}) {
  const [editing, setEditing] = useState(false)
  const query = useDeliveryResource(
    { resource: "backfills", page: search.bp, pageSize: search.bps },
    active && role !== "viewer"
  )
  const scopesQuery = useDeliveryResource(
    { resource: "scopes", page: 1, pageSize: 25 },
    active && editing && role !== "viewer"
  )
  const backfills =
    query.data?.resource === "backfills"
      ? { ok: true as const, data: query.data.result }
      : null
  const backfillRows = backfills?.data.data ?? null
  const backfillPagination = backfills?.data.pagination ?? null
  const scopes =
    scopesQuery.data?.resource === "scopes" ? scopesQuery.data.result.data : []
  const state = { initialLoading: query.isPending, pending: query.isFetching }
  const create = useServerFn(createHistoricalBackfill)
  const cancel = useServerFn(cancelHistoricalBackfill)
  const preview = useServerFn(previewHistoricalBackfill)
  const queryClient = useQueryClient()
  const { reportError } = useOperationsRefresh()
  const [actionError, setActionError] = useState("")
  const [creating, setCreating] = useState(false)
  const [previewing, setPreviewing] = useState(false)
  const [confirmed, setConfirmed] = useState(false)
  const [previewResult, setPreviewResult] = useState<Awaited<
    ReturnType<typeof previewHistoricalBackfill>
  > | null>(null)
  const [previewKey, setPreviewKey] = useState("")
  const previewRevision = useRef(0)
  // An empty end takes the chosen start, and keeps following it until the
  // operator sets the end themselves.
  const endFollowsStart = useRef(false)
  const [backfillDraft, setBackfillDraft] = useState({
    provider: "",
    dataset: "",
    start: "",
    end: "",
  })
  // Only for member-selecting datasets, so it never gates draft completion.
  const [memberMode, setMemberMode] = useState<BackfillMemberMode>("gaps")
  const [granularity, setGranularity] = useState<BackfillGranularity>("date")
  const [symbolText, setSymbolText] = useState("")
  const refresh = () =>
    queryClient.invalidateQueries({
      queryKey: ["operations", "delivery-resource"],
    })
  const backfillColumns = useMemo<ColumnDef<HistoricalBackfill, unknown>[]>(
    () => [
      ...baseBackfillColumns,
      {
        id: "actions",
        header: "操作",
        meta: { width: 90, align: "right" },
        cell: ({ row }) =>
          row.original.status === "queued" ||
          row.original.status === "running" ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              aria-label={`取消 ${row.original.provider}/${row.original.dataset_key} ${row.original.start_date} – ${row.original.end_date} 回補`}
              onClick={() =>
                void cancel({ data: { requestId: row.original.request_id } })
                  .then(() =>
                    queryClient.invalidateQueries({
                      queryKey: ["operations", "delivery-resource"],
                    })
                  )
                  .catch(error => {
                    if (!reportError(error))
                      setActionError("取消回補請求失敗。")
                  })
              }
            >
              取消
            </Button>
          ) : null,
      },
    ],
    [cancel, queryClient, reportError]
  )
  const openDays = previewResult?.days.filter(day => day.valid) ?? []
  const closedDays =
    previewResult?.days.filter(day => day.reason === "market_closed") ?? []
  const draftComplete = Object.values(backfillDraft).every(Boolean)
  const intraday = INTRADAY_DATASETS.includes(backfillDraft.dataset)
  // Only an intraday feed backfills whole months; others always go date by date.
  const monthly = intraday && granularity === "month"
  const requestStart = monthly
    ? monthStartDate(backfillDraft.start)
    : backfillDraft.start
  const requestEnd = monthly
    ? monthEndDate(backfillDraft.end)
    : backfillDraft.end
  const requestGranularity = monthly ? ("month" as const) : undefined
  const previewMonths = previewResult?.months ?? []
  const fetchMonths = previewMonths.filter(month => month.days > 0)
  const fetchDays = fetchMonths.reduce((total, month) => total + month.days, 0)
  const previewCanCreate = Boolean(
    previewResult?.scope_valid &&
    (monthly ? fetchMonths.length > 0 : previewResult.days.length > 0)
  )
  const dailySelecting = DAILY_SELECTION_DATASETS.includes(
    backfillDraft.dataset
  )
  const selecting = intraday || dailySelecting
  // An intraday day never changes once published, so it is never refetched whole;
  // a one-member feed (TWSE, TPEx) has nothing for a symbol list to choose.
  const symbolSelecting = SYMBOL_SELECTION_DATASETS.includes(
    backfillDraft.dataset
  )
  const modes: BackfillMemberMode[] = [
    "gaps",
    ...(symbolSelecting ? (["symbols"] as const) : []),
    ...(dailySelecting && backfillDraft.provider !== "factset"
      ? (["all"] as const)
      : []),
  ]
  const mode: BackfillMemberMode =
    selecting && modes.includes(memberMode) ? memberMode : "gaps"
  const parsedSymbols = parseBackfillSymbols(
    selecting && mode === "symbols" ? symbolText : ""
  )
  const symbolError =
    selecting && mode === "symbols" && parsedSymbols.symbols.length === 0
      ? "請至少填入一個代號。"
      : backfillSymbolsError(parsedSymbols)
  // Without a list a selecting date fetches its gaps.
  const requestSymbols =
    parsedSymbols.symbols.length > 0 ? parsedSymbols.symbols : undefined
  const requestScope =
    dailySelecting && mode === "all" ? ("all" as const) : undefined
  const draftKey = [
    monthly ? "month" : "date",
    backfillDraft.provider,
    backfillDraft.dataset,
    backfillDraft.start,
    backfillDraft.end,
    selecting ? mode : "",
    requestSymbols?.join(",") ?? "",
  ].join(":")
  // The members each open date would fetch, as the preview counted them.
  const memberDays = selecting
    ? openDays.filter(day => typeof day.members === "number")
    : []
  const memberTotal = memberDays.reduce(
    (total, day) => total + (day.members ?? 0),
    0
  )
  const emptyDays = memberDays.filter(day => day.members === 0)
  const datasetsForProvider = (provider: string) =>
    scopes
      .filter(scope => scope.provider === provider)
      .map(scope => scope.dataset_key)
  // A prefilled alert may name a scope the list does not contain yet; keep the
  // selected value as an option so the trigger and form value stay visible.
  const withSelected = (options: string[], selected: string) =>
    [...new Set(selected ? [...options, selected] : options)].sort()
  const providerOptions = withSelected(
    scopes.map(scope => scope.provider),
    backfillDraft.provider
  )
  const datasetOptions = backfillDraft.provider
    ? withSelected(
        datasetsForProvider(backfillDraft.provider),
        backfillDraft.dataset
      )
    : []

  useEffect(() => {
    if (!active || !backfillPagination) return
    const page = Math.min(
      search.bp,
      Math.max(backfillPagination.total_pages, 1)
    )
    if (page !== search.bp) updateSearch({ ...search, bp: page })
  }, [active, backfillPagination, search, updateSearch])

  const historicalPagination: PaginationState = {
    pageIndex: Math.max(search.bp - 1, 0),
    pageSize: search.bps,
  }
  const invalidatePreview = useCallback(() => {
    previewRevision.current += 1
    setPreviewResult(null)
    setPreviewKey("")
    setConfirmed(false)
    setPreviewing(false)
  }, [])
  useEffect(() => {
    if (!seed) return
    setEditing(true)
    setBackfillDraft({
      provider: seed.source,
      dataset: seed.dataset_key,
      start: seed.expected_data_date,
      end: seed.expected_data_date,
    })
    endFollowsStart.current = false
    setMemberMode("gaps")
    setGranularity("date")
    setSymbolText("")
    invalidatePreview()
    setActionError("")
  }, [seed, invalidatePreview])
  const updateBackfillDraft = (
    field: keyof typeof backfillDraft,
    value: string
  ) => {
    if (field === "start" && (!backfillDraft.end || endFollowsStart.current)) {
      endFollowsStart.current = Boolean(value)
      setBackfillDraft(current => ({ ...current, start: value, end: value }))
    } else {
      if (field === "end") endFollowsStart.current = false
      setBackfillDraft(current => ({ ...current, [field]: value }))
    }
    invalidatePreview()
    setActionError("")
  }
  const selectBackfillProvider = (provider: string) => {
    const datasets = datasetsForProvider(provider)
    setBackfillDraft(current => ({
      ...current,
      provider,
      dataset: datasets.includes(current.dataset)
        ? current.dataset
        : datasets.length === 1
          ? (datasets[0] ?? "")
          : "",
    }))
    invalidatePreview()
    setActionError("")
  }
  return (
    <>
      <QueryStatus
        hasData={query.data !== undefined}
        pending={query.isFetching}
        error={query.error}
        updatedAt={query.dataUpdatedAt}
        label="回補紀錄"
        onRetry={() => void query.refetch({ cancelRefetch: false })}
      />
      {role !== "viewer" && (
        <Panel
          className="mt-1"
          title="供應商歷史回補"
          icon={<Clock3 size={19} />}
          result={{ ok: true, data: null }}
        >
          <div className="mb-3 flex items-center justify-between gap-2">
            <h3 className="text-sm font-semibold">回補請求紀錄</h3>
            <Button
              type="button"
              size="sm"
              aria-expanded={editing}
              aria-controls="backfill-editor"
              onClick={() => setEditing(!editing)}
            >
              {editing ? "收合回補表單" : "新增回補"}
            </Button>
          </div>
          {editing && (
            <QueryStatus
              hasData={scopesQuery.data !== undefined}
              pending={scopesQuery.isFetching}
              error={scopesQuery.error}
              updatedAt={scopesQuery.dataUpdatedAt}
              label="回補範圍"
              onRetry={() => void scopesQuery.refetch({ cancelRefetch: false })}
            />
          )}
          <form
            hidden={!editing}
            id="backfill-editor"
            className="mb-6 overflow-hidden rounded-xl border border-line bg-surface"
            onSubmit={event => {
              event.preventDefault()
              if (creating) return
              if (!confirmed) {
                setActionError(
                  monthly
                    ? "請先確認整月回補的執行規則。"
                    : "請先確認同一 provider 會依日期順序執行。"
                )
                return
              }
              if (
                !previewResult ||
                previewKey !== draftKey ||
                !previewCanCreate
              ) {
                setActionError("範圍內所有日期都必須通過交易日驗證。")
                return
              }
              setCreating(true)
              setActionError("")
              void create({
                data: {
                  provider: backfillDraft.provider,
                  datasetKey: backfillDraft.dataset,
                  startDate: requestStart,
                  endDate: requestEnd,
                  requestKey: crypto.randomUUID(),
                  symbols: requestSymbols,
                  memberScope: requestScope,
                  granularity: requestGranularity,
                },
              })
                .then(() => {
                  setEditing(false)
                  invalidatePreview()
                  updateSearch(current => ({ ...current, bp: 1 }))
                  return refresh()
                })
                .catch(error => {
                  if (!reportError(error)) setActionError("建立回補請求失敗。")
                })
                .finally(() => setCreating(false))
            }}
          >
            <section className="grid gap-4 p-4 sm:p-5">
              <BackfillStepHeader
                step={1}
                title="選擇回補範圍"
                description="可從上方缺漏列帶入，或手動指定已啟用的 provider、dataset 與日期。"
                status={draftComplete ? "complete" : "active"}
              />
              {backfillDraft.provider === "factset" && (
                <p className="m-0 text-sm text-muted">
                  FactSet
                  僅供人工補缺。依申請時已發布的港交所現行清單回補，指定代號也會跳過已有日線的日期。
                  後續清單更新不會改變這次回補的成員。
                </p>
              )}
              <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                <div className="grid gap-1.5">
                  <Label htmlFor="backfill-provider">供應商</Label>
                  <Select
                    required
                    name="provider"
                    value={backfillDraft.provider}
                    disabled={providerOptions.length === 0}
                    onValueChange={selectBackfillProvider}
                  >
                    <SelectTrigger id="backfill-provider">
                      <SelectValue
                        placeholder={
                          scopesQuery.isPending
                            ? "正在載入供應商…"
                            : "選擇供應商"
                        }
                      />
                    </SelectTrigger>
                    <SelectContent>
                      {providerOptions.map(provider => (
                        <SelectItem key={provider} value={provider}>
                          {provider}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
                <div className="grid gap-1.5">
                  <Label htmlFor="backfill-dataset">資料集</Label>
                  <Select
                    required
                    name="dataset"
                    value={backfillDraft.dataset}
                    disabled={datasetOptions.length === 0}
                    onValueChange={value =>
                      updateBackfillDraft("dataset", value)
                    }
                  >
                    <SelectTrigger id="backfill-dataset">
                      <SelectValue
                        placeholder={
                          backfillDraft.provider
                            ? "選擇資料集"
                            : "請先選擇供應商"
                        }
                      >
                        {datasetLabel(backfillDraft.dataset)}
                      </SelectValue>
                    </SelectTrigger>
                    <SelectContent>
                      {datasetOptions.map(dataset => (
                        <SelectItem key={dataset} value={dataset}>
                          <DatasetLabel datasetKey={dataset} />
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
                <div className="grid gap-1.5">
                  <Label htmlFor="backfill-start">
                    {monthly ? "起始月份" : "起始日期"}
                  </Label>
                  <Input
                    required
                    id="backfill-start"
                    name="start"
                    type={monthly ? "month" : "date"}
                    aria-label={monthly ? "回補起始月份" : "回補起始日期"}
                    value={backfillDraft.start}
                    onChange={event =>
                      updateBackfillDraft("start", event.target.value)
                    }
                  />
                </div>
                <div className="grid gap-1.5">
                  <Label htmlFor="backfill-end">
                    {monthly ? "結束月份" : "結束日期"}
                  </Label>
                  <Input
                    required
                    id="backfill-end"
                    name="end"
                    type={monthly ? "month" : "date"}
                    aria-label={monthly ? "回補結束月份" : "回補結束日期"}
                    value={backfillDraft.end}
                    onChange={event =>
                      updateBackfillDraft("end", event.target.value)
                    }
                  />
                </div>
              </div>
              {intraday && (
                <div className="grid gap-1.5 sm:max-w-xs">
                  <Label htmlFor="backfill-granularity">回補方式</Label>
                  <Select
                    name="granularity"
                    value={granularity}
                    onValueChange={value => {
                      setGranularity(value as BackfillGranularity)
                      // A date and a month input hold different values.
                      setBackfillDraft(current => ({
                        ...current,
                        start: "",
                        end: "",
                      }))
                      endFollowsStart.current = false
                      invalidatePreview()
                      setActionError("")
                    }}
                  >
                    <SelectTrigger id="backfill-granularity">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {(["date", "month"] as const).map(value => (
                        <SelectItem key={value} value={value}>
                          {granularityLabels[value]}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  <p className="m-0 text-xs leading-relaxed text-muted">
                    {monthly
                      ? "每檔一次交付整個月並直接寫入月檔；只抓沒有 daily plan、尚未儲存的交易日，用目前的名單，不受回補窗口限制。帳號用量超過 4,000 MB 時暫停到隔天 08:00。"
                      : "逐一回補範圍內的交易日。"}
                  </p>
                </div>
              )}
              {selecting && (
                <div className="grid gap-3">
                  <div className="grid gap-1.5 sm:max-w-xs">
                    <Label htmlFor="backfill-member-mode">成員範圍</Label>
                    <Select
                      name="member_mode"
                      value={mode}
                      onValueChange={value => {
                        setMemberMode(value as BackfillMemberMode)
                        invalidatePreview()
                        setActionError("")
                      }}
                    >
                      <SelectTrigger id="backfill-member-mode">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {modes.map(value => (
                          <SelectItem key={value} value={value}>
                            {memberModeLabels[value]}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                    <p className="m-0 text-xs leading-relaxed text-muted">
                      {monthly && mode === "gaps"
                        ? "名單上每一檔都抓，但只抓它在該月還沒有的交易日。"
                        : mode === "gaps"
                          ? "每個日期只抓還沒有結果的成員：沒有這個供應商寫入的資料、沒有無資料證據、也不是已知取不到。"
                          : mode === "symbols"
                            ? "只抓清單上的代號，不論是否已有資料。"
                            : "每個日期抓全部成員並取代已存的值，例如更新供應商的每日初值。"}
                    </p>
                  </div>
                  {mode === "symbols" && (
                    <div className="grid gap-1.5">
                      <Label htmlFor="backfill-symbols">代號清單</Label>
                      <textarea
                        id="backfill-symbols"
                        name="symbols"
                        className="min-h-20 rounded-lg border border-line-strong bg-surface p-3 font-mono text-sm text-ink"
                        placeholder="例如 2330 7869"
                        aria-describedby="backfill-symbols-help"
                        aria-invalid={symbolError ? true : undefined}
                        value={symbolText}
                        onChange={event => {
                          setSymbolText(event.target.value)
                          invalidatePreview()
                          setActionError("")
                        }}
                      />
                      <p
                        id="backfill-symbols-help"
                        className="m-0 text-xs leading-relaxed text-muted"
                      >
                        以空白、逗號或換行分隔，最多 200 個。
                      </p>
                      {symbolError && (
                        <p className="m-0 text-xs text-danger" role="alert">
                          {symbolError}
                        </p>
                      )}
                    </div>
                  )}
                </div>
              )}
            </section>

            <section className="grid gap-4 border-t border-line bg-surface-soft/50 p-4 sm:p-5">
              <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                <BackfillStepHeader
                  step={2}
                  title="驗證交易日"
                  description="先確認 provider scope、日期範圍與每個交易日都可執行。"
                  status={
                    previewCanCreate
                      ? "complete"
                      : draftComplete
                        ? "active"
                        : "pending"
                  }
                />
                <Button
                  type="button"
                  variant="outline"
                  disabled={
                    !draftComplete || previewing || Boolean(symbolError)
                  }
                  aria-busy={previewing}
                  onClick={() => {
                    const input = {
                      provider: backfillDraft.provider,
                      datasetKey: backfillDraft.dataset,
                      startDate: requestStart,
                      endDate: requestEnd,
                      symbols: requestSymbols,
                      memberScope: requestScope,
                      granularity: requestGranularity,
                    }
                    const key = draftKey
                    const revision = ++previewRevision.current
                    setPreviewing(true)
                    setPreviewResult(null)
                    setPreviewKey("")
                    setConfirmed(false)
                    setActionError("")
                    void preview({ data: input })
                      .then(value => {
                        if (previewRevision.current !== revision) return
                        setPreviewResult(value)
                        setPreviewKey(key)
                      })
                      .catch(error => {
                        if (reportError(error)) return
                        if (previewRevision.current !== revision) return
                        setActionError("交易日驗證失敗。")
                      })
                      .finally(() => {
                        if (previewRevision.current !== revision) return
                        setPreviewing(false)
                      })
                  }}
                >
                  {previewing ? "驗證中…" : "驗證交易日"}
                </Button>
              </div>
              {previewResult ? (
                <Alert
                  variant={
                    previewCanCreate
                      ? closedDays.length > 0
                        ? "warning"
                        : "success"
                      : "destructive"
                  }
                  role="status"
                >
                  {previewCanCreate ? (
                    <CheckCircle2 aria-hidden="true" />
                  ) : (
                    <AlertTriangle aria-hidden="true" />
                  )}
                  <AlertTitle>
                    {previewCanCreate
                      ? "範圍有效；抓取與略過日期會在建立時凍結。"
                      : `範圍無效：${formatBackfillScopeReason(previewResult.scope_reason)}`}
                  </AlertTitle>
                  {monthly ? (
                    <AlertDescription>
                      可建立 {fetchMonths.length} 個月份工作項目，共 {fetchDays}{" "}
                      個要抓的交易日
                      {fetchMonths[0]?.members != null &&
                        `，每月 ${fetchMonths[0].members} 檔`}
                      。
                      {previewMonths.length > fetchMonths.length &&
                        ` 沒有要抓的交易日的 ${previewMonths.length - fetchMonths.length} 個月份會在建立時直接結束。`}
                      {fetchMonths.length > 0 && (
                        <>
                          {" "}
                          {fetchMonths
                            .map(
                              month =>
                                `${month.month.slice(0, 7)} ${month.days} 天`
                            )
                            .join("、")}
                          。
                        </>
                      )}
                    </AlertDescription>
                  ) : (
                    <AlertDescription>
                      可建立 {openDays.length} 個抓取日期工作項目；略過{" "}
                      {closedDays.length} 個依設定略過日期。
                      {closedDays.length > 0 && (
                        <>
                          略過日期：
                          {closedDays.map(day => day.trade_date).join("、")}。
                        </>
                      )}
                      {previewCanCreate && memberDays.length > 0 && (
                        <>
                          {" "}
                          {mode === "all"
                            ? "全部成員"
                            : requestSymbols
                              ? "指定代號"
                              : "缺口"}
                          共 {memberTotal} 檔次：
                          {memberDays
                            .map(day => `${day.trade_date} ${day.members} 檔`)
                            .join("、")}
                          。
                          {emptyDays.length > 0 &&
                            ` 沒有要抓的成員的 ${emptyDays.length} 個日期會在建立時直接結束。`}
                        </>
                      )}
                    </AlertDescription>
                  )}
                </Alert>
              ) : (
                <div
                  className="rounded-lg border border-dashed border-line bg-surface px-4 py-3 text-sm text-muted"
                  role="status"
                  aria-live="polite"
                >
                  {previewing
                    ? "正在驗證回補範圍與交易日…"
                    : draftComplete
                      ? "參數已齊全，請執行交易日驗證。"
                      : "請先完成所有回補參數。"}
                </div>
              )}
            </section>

            <section className="grid gap-4 border-t border-line p-4 sm:p-5">
              <BackfillStepHeader
                step={3}
                title="確認並建立"
                description="確認執行規則後才會送出；建立請求不會手動關閉缺漏 alert。"
                status={
                  confirmed
                    ? "complete"
                    : previewCanCreate
                      ? "active"
                      : "pending"
                }
              />
              <label className="flex cursor-pointer items-start gap-3 rounded-lg border border-line bg-surface-soft p-3 text-sm text-ink">
                <input
                  className="mt-0.5 size-4 shrink-0 accent-accent"
                  checked={confirmed}
                  disabled={!previewCanCreate || previewing}
                  onChange={event => setConfirmed(event.target.checked)}
                  type="checkbox"
                />
                <span className="leading-relaxed">
                  {monthly
                    ? "我確認月份會依序執行、每抓 200 檔讓 daily 先跑，帳號用量超過 4,000 MB 時暫停到配額重置。"
                    : "我確認同一 provider 的日期會依序執行；任一日期終止失敗會停止後續日期。"}
                </span>
              </label>
              {actionError && (
                <Alert variant="destructive" role="alert">
                  <AlertTriangle aria-hidden="true" />
                  <AlertDescription>{actionError}</AlertDescription>
                </Alert>
              )}
              <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                <p className="m-0 text-xs leading-relaxed text-muted">
                  {previewCanCreate
                    ? monthly
                      ? `驗證已通過；將建立 ${fetchMonths.length} 個月份工作項目，勾選確認後即可送出。`
                      : `驗證已通過；將建立 ${openDays.length} 個抓取日期工作項目，勾選確認後即可送出原始範圍。`
                    : "完成前兩個步驟後才能建立回補。"}
                </p>
                <Button
                  disabled={
                    creating || previewing || !confirmed || !previewCanCreate
                  }
                  className="w-full sm:w-auto"
                  size="lg"
                  type="submit"
                >
                  {creating ? "建立中…" : "建立回補"}
                  {!creating && <ArrowRight aria-hidden="true" />}
                </Button>
              </div>
            </section>
          </form>

          <DataTable
            ariaLabel="回補請求紀錄"
            columns={backfillColumns}
            data={backfillRows ?? []}
            getRowId={row => row.request_id}
            isLoading={state.initialLoading}
            isRefreshing={state.pending && !state.initialLoading}
            refreshingState={null}
            error={query.data === undefined ? query.error : undefined}
            errorState={null}
            emptyState="尚無歷史回補請求。"
            renderExpandedRow={({ original }) => (
              <div className="space-y-2">
                <DatasetLabel datasetKey={original.dataset_key} copyable />
                <BackfillItemsTable
                  active={active}
                  requestId={original.request_id}
                  month={original.granularity === "month"}
                />
              </div>
            )}
            fillAvailableWidth
            manualPagination
            pagination={historicalPagination}
            pageCount={Math.max(backfillPagination?.total_pages ?? 1, 1)}
            rowCount={backfillPagination?.total_records ?? 0}
            pageSizeOptions={[25, 50, 100]}
            paginationAriaLabel="歷史回補請求分頁"
            onPaginationChange={next => {
              const value =
                typeof next === "function" ? next(historicalPagination) : next
              updateSearch({
                ...search,
                bp: value.pageSize === search.bps ? value.pageIndex + 1 : 1,
                bps: value.pageSize as DeliveriesPageSearch["bps"],
              })
            }}
          />
        </Panel>
      )}
    </>
  )
}
