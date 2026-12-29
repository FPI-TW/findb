import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { useServerFn } from "@tanstack/react-start"
import type { ColumnDef } from "@tanstack/react-table"
import { ArrowRightLeft, History } from "lucide-react"
import { type FormEvent, useMemo, useState } from "react"

import { QueryStatus } from "../../components/AsyncState"
import { DatasetLabel } from "../../components/DatasetLabel"
import {
  manualQueryOptions,
  useRegisterOperationsQuery,
} from "../../components/OperationsRefresh"
import { useProtectedQueryScope } from "../../components/ProtectedQueryScope"
import { DataTable } from "../../components/data-table"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "../../components/ui/alert-dialog"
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
import { toast } from "../../components/ui/toast"
import type { AdminRole } from "../../lib/admin-governance-api"
import {
  type CandidateStatus,
  NOTE_MAX_LENGTH,
  type SymbolChange,
  type SymbolChangeCandidate,
} from "../../lib/symbol-change-api"
import {
  confirmSymbolChangeCandidate,
  dismissSymbolChangeCandidate,
  loadSymbolChangeCandidates,
  loadSymbolChanges,
} from "../../lib/symbol-change.functions"
import { formatDate, Panel } from "./operations.shared"

const STATUS_LABELS: Record<CandidateStatus, string> = {
  open: "待確認",
  confirmed: "已確認",
  dismissed: "已駁回",
}

type Decision = {
  candidate: SymbolChangeCandidate
  action: "confirm" | "dismiss"
}

function Listing({ symbol, name }: { symbol: string; name?: string }) {
  return (
    <>
      <span className="block font-mono font-medium">{symbol}</span>
      {name ? (
        <span className="block text-xs text-muted wrap-anywhere">{name}</span>
      ) : null}
    </>
  )
}

function DecisionDialog({
  decision,
  note,
  pending,
  onNoteChange,
  onCancel,
  onSubmit,
}: {
  decision: Decision | null
  note: string
  pending: boolean
  onNoteChange: (value: string) => void
  onCancel: () => void
  onSubmit: () => void
}) {
  const confirm = decision?.action === "confirm"
  const candidate = decision?.candidate
  return (
    <AlertDialog
      open={decision !== null}
      onOpenChange={open => {
        if (!open) onCancel()
      }}
    >
      {candidate && (
        <AlertDialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto">
          <AlertDialogHeader>
            <AlertDialogTitle>
              {confirm ? "確認改代號？" : "駁回改代號候選？"}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {confirm
                ? `將登記 ${candidate.old_symbol} 自 ${candidate.effective_date} 起改為 ${candidate.new_symbol}，並重算受影響的 plan。登記後可在下方紀錄撤銷。`
                : `${candidate.old_symbol} 與 ${candidate.new_symbol} 不是同一檔標的；駁回後同一組代號不會再列為候選。`}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <div className="space-y-1.5">
            <Label htmlFor="symbol-change-note">
              {confirm ? "依據" : "駁回原因"}
            </Label>
            <textarea
              id="symbol-change-note"
              className="min-h-24 w-full rounded-lg border border-line-strong bg-surface p-3 text-sm text-ink"
              maxLength={NOTE_MAX_LENGTH}
              value={note}
              aria-describedby="symbol-change-note-hint"
              onChange={event => onNoteChange(event.target.value)}
            />
            <p id="symbol-change-note-hint" className="text-xs text-muted">
              {confirm
                ? "已帶入偵測摘要；請補上交易所公告或公司申報文件的網址。"
                : "例如：兩者是同一發行人的不同基金。"}
            </p>
          </div>
          <AlertDialogFooter>
            <AlertDialogCancel onClick={onCancel}>取消</AlertDialogCancel>
            <AlertDialogAction
              disabled={pending || note.trim() === ""}
              onClick={event => {
                event.preventDefault()
                onSubmit()
              }}
            >
              {confirm ? "確認並登記" : "駁回"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      )}
    </AlertDialog>
  )
}

function CandidatesPanel({ role }: { role: AdminRole }) {
  const load = useServerFn(loadSymbolChangeCandidates)
  const confirmCandidate = useServerFn(confirmSymbolChangeCandidate)
  const dismissCandidate = useServerFn(dismissSymbolChangeCandidate)
  const scope = useProtectedQueryScope()
  const queryClient = useQueryClient()
  const [status, setStatus] = useState<CandidateStatus>("open")
  const [decision, setDecision] = useState<Decision | null>(null)
  const [note, setNote] = useState("")
  const queryKey = [
    "operations",
    "symbol-change-candidates",
    scope,
    status,
  ] as const
  useRegisterOperationsQuery(queryKey)
  const candidates = useQuery({
    ...manualQueryOptions,
    queryKey,
    queryFn: () => load({ data: { status } }),
  })
  const decide = useMutation({
    mutationFn: async ({ candidate, action }: Decision) => {
      const data = { candidateId: candidate.candidate_id }
      if (action === "confirm")
        await confirmCandidate({ data: { ...data, evidence: note } })
      else await dismissCandidate({ data: { ...data, reason: note } })
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: ["operations", "symbol-change-candidates", scope],
      })
      void queryClient.invalidateQueries({
        queryKey: ["operations", "symbol-changes", scope],
      })
    },
  })
  const canDecide = role === "owner"

  function open(candidate: SymbolChangeCandidate, action: Decision["action"]) {
    setNote(action === "confirm" ? candidate.suggested_evidence : "")
    setDecision({ candidate, action })
  }

  async function submit() {
    if (!decision) return
    const { candidate, action } = decision
    try {
      await decide.mutateAsync(decision)
      setDecision(null)
      toast.success(action === "confirm" ? "已登記改代號" : "已駁回候選", {
        description: `${candidate.old_symbol} → ${candidate.new_symbol}`,
      })
    } catch (reason) {
      toast.error(action === "confirm" ? "登記失敗" : "駁回失敗", {
        description: reason instanceof Error ? reason.message : "請稍後再試。",
      })
    }
  }

  const columns = useMemo<ColumnDef<SymbolChangeCandidate, unknown>[]>(
    () => [
      {
        accessorKey: "effective_date",
        header: "生效日",
        meta: { minWidth: 120, pin: "left" },
      },
      {
        accessorKey: "old_symbol",
        header: "舊代號",
        meta: { minWidth: 200 },
        cell: ({ row }) => (
          <Listing
            symbol={row.original.old_symbol}
            name={row.original.old_name}
          />
        ),
      },
      {
        accessorKey: "new_symbol",
        header: "新代號",
        meta: { minWidth: 200 },
        cell: ({ row }) => (
          <Listing
            symbol={row.original.new_symbol}
            name={row.original.new_name}
          />
        ),
      },
      { accessorKey: "exchange", header: "交易所", meta: { minWidth: 90 } },
      {
        accessorKey: "dataset_key",
        header: "名單",
        meta: { minWidth: 180 },
        cell: ({ row }) => (
          <DatasetLabel datasetKey={row.original.dataset_key} />
        ),
      },
      {
        accessorKey: "detected_at",
        header: "偵測時間",
        meta: { minWidth: 170 },
        cell: context => formatDate(context.getValue<string>()),
      },
      {
        id: "decision",
        header: "處理",
        enableSorting: false,
        meta: { minWidth: 220, pin: "right", mobileWide: true },
        cell: ({ row }) => {
          const candidate = row.original
          if (candidate.status !== "open")
            return (
              <>
                <span className="block text-xs">
                  {candidate.decided_by}・{formatDate(candidate.decided_at)}
                </span>
                {candidate.decision_note ? (
                  <span className="block text-xs text-muted wrap-anywhere">
                    {candidate.decision_note}
                  </span>
                ) : null}
              </>
            )
          if (!canDecide)
            return <span className="text-xs text-muted">待 Owner 確認</span>
          const ready =
            Boolean(candidate.old_instrument_id) &&
            Boolean(candidate.new_instrument_id)
          return (
            <div className="flex flex-wrap items-center gap-2">
              <Button
                size="sm"
                type="button"
                disabled={!ready}
                title={ready ? undefined : "新代號寫入第一筆資料後才能確認"}
                aria-label={`確認 ${candidate.old_symbol} 改為 ${candidate.new_symbol}`}
                onClick={() => open(candidate, "confirm")}
              >
                確認
              </Button>
              <Button
                size="sm"
                variant="outline"
                type="button"
                aria-label={`駁回 ${candidate.old_symbol} 改為 ${candidate.new_symbol}`}
                onClick={() => open(candidate, "dismiss")}
              >
                駁回
              </Button>
              {ready ? null : (
                <span className="text-xs text-muted">新代號尚無資料</span>
              )}
            </div>
          )
        },
      },
    ],
    [canDecide]
  )

  return (
    <Panel
      title="改代號候選"
      icon={<ArrowRightLeft size={19} />}
      result={{ ok: true, data: null }}
    >
      <p className="mb-3 text-sm text-muted">
        名單發布時，交易所與證券名稱相同、只換了代號的組合會列在這裡。確認後才會成為改代號紀錄；連名稱一起改的公司不會出現，仍需手動登記。
      </p>
      <div className="mb-3 flex flex-wrap items-end gap-3">
        <div className="space-y-1.5">
          <Label htmlFor="symbol-change-candidate-status">狀態</Label>
          <Select
            value={status}
            onValueChange={value => setStatus(value as CandidateStatus)}
          >
            <SelectTrigger
              id="symbol-change-candidate-status"
              aria-label="候選狀態"
              className="w-36"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {(Object.keys(STATUS_LABELS) as CandidateStatus[]).map(key => (
                <SelectItem key={key} value={key}>
                  {STATUS_LABELS[key]}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
      </div>
      <QueryStatus
        hasData={candidates.data !== undefined}
        pending={candidates.isFetching}
        error={candidates.error}
        updatedAt={candidates.dataUpdatedAt}
        onRetry={() => void candidates.refetch({ cancelRefetch: false })}
        label="改代號候選"
      />
      <DataTable
        ariaLabel="改代號候選"
        columns={columns}
        data={candidates.data?.data ?? []}
        getRowId={row => row.candidate_id}
        isLoading={candidates.isPending}
        isRefreshing={candidates.isFetching && !candidates.isPending}
        refreshingState={null}
        error={candidates.data === undefined ? candidates.error : undefined}
        errorState={null}
        emptyState={`沒有${STATUS_LABELS[status]}的候選。`}
        stackOnMobile
        fillAvailableWidth
      />
      <DecisionDialog
        decision={decision}
        note={note}
        pending={decide.isPending}
        onNoteChange={setNote}
        onCancel={() => setDecision(null)}
        onSubmit={() => void submit()}
      />
    </Panel>
  )
}

function RecordsPanel() {
  const load = useServerFn(loadSymbolChanges)
  const scope = useProtectedQueryScope()
  const [draft, setDraft] = useState("")
  const [symbol, setSymbol] = useState("")
  const [includeRetired, setIncludeRetired] = useState(false)
  const request = { symbol, includeRetired }
  const queryKey = ["operations", "symbol-changes", scope, request] as const
  useRegisterOperationsQuery(queryKey)
  const records = useQuery({
    ...manualQueryOptions,
    queryKey,
    queryFn: () => load({ data: request }),
  })

  function search(event: FormEvent) {
    event.preventDefault()
    setSymbol(draft.trim().toUpperCase())
  }

  const columns = useMemo<ColumnDef<SymbolChange, unknown>[]>(
    () => [
      {
        accessorKey: "effective_date",
        header: "生效日",
        meta: { minWidth: 120, pin: "left" },
      },
      {
        id: "symbols",
        accessorFn: row => `${row.old_symbol} → ${row.new_symbol}`,
        header: "改代號",
        meta: { minWidth: 170 },
        cell: context => (
          <span className="font-mono font-medium">
            {context.getValue<string>()}
          </span>
        ),
      },
      { accessorKey: "market", header: "市場", meta: { minWidth: 80 } },
      {
        accessorKey: "evidence",
        header: "依據",
        meta: { minWidth: 280, mobileWide: true },
        cell: context => (
          <span className="text-xs wrap-anywhere">
            {context.getValue<string>()}
          </span>
        ),
      },
      {
        accessorKey: "created_by",
        header: "登記者",
        meta: { minWidth: 180 },
        cell: ({ row }) => (
          <>
            <span className="block font-mono text-xs">
              {row.original.created_by}
            </span>
            <span className="block text-xs text-muted">
              {formatDate(row.original.created_at)}
            </span>
          </>
        ),
      },
      {
        id: "state",
        accessorFn: row => (row.retired_at ? "retired" : "active"),
        header: "狀態",
        meta: { minWidth: 160 },
        cell: ({ row }) =>
          row.original.retired_at ? (
            <>
              <Badge variant="secondary">已撤銷</Badge>
              <span className="mt-1 block text-xs text-muted wrap-anywhere">
                {row.original.retired_reason}
              </span>
            </>
          ) : (
            <Badge>有效</Badge>
          ),
      },
    ],
    []
  )

  return (
    <Panel
      title="改代號紀錄"
      icon={<History size={19} />}
      result={{ ok: true, data: null }}
    >
      <p className="mb-3 text-sm text-muted">
        新舊代號是兩個商品，資料不合併；紀錄讓缺口、回補與 Serve
        的商品資訊連到新代號。FMP 清單自動登記的紀錄以{" "}
        <span className="font-mono">system:symbol-change-list</span> 標示。
      </p>
      <form className="mb-3 flex flex-wrap items-end gap-3" onSubmit={search}>
        <div className="space-y-1.5">
          <Label htmlFor="symbol-change-symbol">代號</Label>
          <Input
            id="symbol-change-symbol"
            className="w-40 font-mono"
            maxLength={50}
            placeholder="新或舊代號"
            value={draft}
            onChange={event => setDraft(event.target.value)}
          />
        </div>
        <Button type="submit" variant="outline">
          查詢
        </Button>
        <label className="flex items-center gap-2 pb-2 text-sm">
          <input
            type="checkbox"
            checked={includeRetired}
            onChange={event => setIncludeRetired(event.target.checked)}
          />
          包含已撤銷
        </label>
      </form>
      <QueryStatus
        hasData={records.data !== undefined}
        pending={records.isFetching}
        error={records.error}
        updatedAt={records.dataUpdatedAt}
        onRetry={() => void records.refetch({ cancelRefetch: false })}
        label="改代號紀錄"
      />
      <DataTable
        ariaLabel="改代號紀錄"
        columns={columns}
        data={records.data?.data ?? []}
        getRowId={row => row.change_id}
        isLoading={records.isPending}
        isRefreshing={records.isFetching && !records.isPending}
        refreshingState={null}
        error={records.data === undefined ? records.error : undefined}
        errorState={null}
        emptyState="沒有符合的改代號紀錄。"
        stackOnMobile
        fillAvailableWidth
      />
    </Panel>
  )
}

export function SymbolChangesPage({ role }: { role: AdminRole }) {
  return (
    <div className="space-y-5">
      <CandidatesPanel role={role} />
      <RecordsPanel />
    </div>
  )
}
