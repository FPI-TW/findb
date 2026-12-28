import type { ColumnDef } from "@tanstack/react-table"
import { useState } from "react"
import type { z } from "zod"

import { DatasetLabel } from "../../components/DatasetLabel"
import { DataTable } from "../../components/data-table"
import { OperationsTabs } from "../../components/OperationsTabs"
import { SOURCE_PROVIDERS } from "../../lib/admin-governance-api"
import { QueryStatus } from "../../components/AsyncState"
import type { providerWorkSchema } from "../../lib/admin-api"
import { useDeliveryResource } from "./delivery.queries"
import { formatLocalDateTime, formatRelativeDate } from "./operations.shared"

const waitLabels: Record<string, string> = {
  recovery_required: "等待確認舊程序已停止並復原原工作",
  provider_active: "等待同供應商目前工作完成",
  not_before: "等待市場收盤或重試時間",
  suspended: "排程已暫停；讓其他可執行工作先行",
  prepared_drain: "等待排空原交付",
  account_cooldown: "等待共用帳號配額或冷卻",
  acquisition_window_closed: "每日抓取窗口外",
  batch_yield: "等待下一批輪替",
}

type ProviderWork = z.infer<typeof providerWorkSchema>["data"][number]

/** Why the round waits, then the provider's own failure class and HTTP status. */
export function failureDetailText(
  detail: NonNullable<ProviderWork["last_failure_detail"]>
): string {
  return [
    detail.reason,
    detail.category,
    detail.http_status === undefined ? undefined : `HTTP ${detail.http_status}`,
    detail.provider_code === undefined
      ? undefined
      : `代碼 ${detail.provider_code}`,
  ]
    .filter(Boolean)
    .join(" · ")
}

const providerWorkColumns: ColumnDef<ProviderWork, unknown>[] = [
  {
    id: "scope",
    header: "供應商 / 資料集",
    meta: { minWidth: 160 },
    cell: ({ row }) => (
      <DatasetLabel
        provider={row.original.provider}
        datasetKey={row.original.dataset_key}
      />
    ),
  },
  {
    id: "source",
    header: "來源 / 日期",
    meta: { minWidth: 130 },
    cell: ({ row }) => (
      <>
        {row.original.execution_profile ?? row.original.kind}
        <div className="text-muted">{row.original.trade_date ?? "維護"}</div>
      </>
    ),
  },
  {
    id: "state",
    header: "狀態 / 順位",
    meta: { minWidth: 140 },
    cell: ({ row }) => {
      const work = row.original
      return (
        <>
          {work.active ? "執行中 · " : ""}
          {work.state}
          {work.drain_only && (
            <div className="font-medium text-ink">僅排空原交付</div>
          )}
          <div className="text-muted">
            {work.position === null ? "—" : `第 ${work.position} 位`}
          </div>
        </>
      )
    },
  },
  {
    accessorKey: "wait_reason",
    header: "等待原因",
    meta: { minWidth: 200, wrap: true },
    cell: context => {
      const reason = context.getValue<string | null>()
      return reason ? (waitLabels[reason] ?? reason) : "—"
    },
  },
  {
    id: "attempts",
    header: "執行次數 / 時間",
    meta: { minWidth: 260, wrap: true },
    cell: ({ row }) => {
      const work = row.original
      return (
        <>
          {/* Queue attempts, not no-data retry rounds: a stop,
              Source error or batch yield also starts one. */}
          第 {work.attempt_number} 次執行
          {/* This attempt's floor: the date's data-ready time on the first,
              the retry time afterwards. Queue order decides when it runs. */}
          <div className="text-muted">
            最早可執行：
            <time dateTime={work.not_before}>
              {formatLocalDateTime(work.not_before)}
            </time>
          </div>
          {work.started_at && (
            <div>
              開始執行：
              <time dateTime={work.started_at}>
                {formatLocalDateTime(work.started_at)}
              </time>
            </div>
          )}
          {work.last_batch?.processed !== undefined && (
            <div>
              最近批次：{work.last_batch.processed} 個成員 ·{" "}
              {work.last_batch.elapsed_seconds ?? 0} 秒
            </div>
          )}
          {work.last_batch?.counts && (
            <div className="text-muted">
              完成 {work.last_batch.counts.complete ?? 0} · 待處理{" "}
              {(work.last_batch.counts.pending ?? 0) +
                (work.last_batch.counts.prepared ?? 0)}{" "}
              · 人工處理 {work.last_batch.counts.manual ?? 0}
            </div>
          )}
          {work.daily_runtime_window?.next_open_at && (
            <div>
              下次開窗：
              <time dateTime={work.daily_runtime_window.next_open_at}>
                {formatLocalDateTime(work.daily_runtime_window.next_open_at)}
              </time>
            </div>
          )}
          {work.last_failure_code && (
            <div>
              最近實際失敗：{work.last_failure_code}
              {work.last_failure_detail &&
                `（${failureDetailText(work.last_failure_detail)}）`}
            </div>
          )}
        </>
      )
    },
  },
  {
    accessorKey: "heartbeat_at",
    header: "心跳",
    meta: { minWidth: 180 },
    cell: context => {
      const heartbeat = context.getValue<string | null>()
      return heartbeat ? (
        <>
          <time dateTime={heartbeat}>{formatLocalDateTime(heartbeat)}</time>
          <div className="text-muted">{formatRelativeDate(heartbeat)}</div>
        </>
      ) : (
        "—"
      )
    },
  },
]

export function ProviderWorkPanel({ active = true }: { active?: boolean }) {
  const [selectedProvider, setSelectedProvider] =
    useState<string>("twelve_data")
  const query = useDeliveryResource(
    { resource: "providerWork", page: 1, pageSize: 100 },
    active
  )
  const result =
    query.data?.resource === "providerWork" ? query.data.result : undefined
  const providers = Array.from(
    new Set([
      ...SOURCE_PROVIDERS,
      ...(result?.data.map(work => work.provider) ?? []),
    ])
  )
  const selected = providers.includes(selectedProvider)
    ? selectedProvider
    : "twelve_data"
  return (
    <section
      className="mb-6 rounded-xl border border-line bg-surface p-4"
      aria-label="供應商工作佇列"
    >
      <h2 className="m-0 text-base font-bold text-ink">供應商工作佇列</h2>
      <p className="mt-1 text-xs text-muted">
        每日抓取、歷史回補與維護共用同供應商 FIFO；不同供應商可同時執行。
      </p>
      <QueryStatus
        hasData={result !== undefined}
        pending={query.isFetching}
        error={query.error}
        updatedAt={query.dataUpdatedAt}
        label="供應商佇列"
        onRetry={() => void query.refetch({ cancelRefetch: false })}
      />
      {result === undefined && !query.error ? (
        <div
          role="status"
          aria-live="polite"
          className="h-16 animate-pulse rounded bg-surface-soft p-4 text-sm text-muted"
        >
          載入供應商佇列…
        </div>
      ) : (
        result && (
          <OperationsTabs
            label="供應商工作佇列分頁"
            tabs={providers.map(provider => ({
              value: provider,
              label: `${provider} (${result.data.filter(work => work.provider === provider).length})`,
            }))}
            selected={selected}
            onChange={setSelectedProvider}
          >
            {provider => {
              if (provider !== selected) return null
              const workItems = result.data.filter(
                work => work.provider === provider
              )
              return workItems.length === 0 ? (
                <p className="text-sm text-muted">
                  此供應商目前沒有等待或執行中的工作。
                </p>
              ) : (
                <DataTable
                  ariaLabel={`${provider} 工作佇列`}
                  columns={providerWorkColumns}
                  data={workItems}
                  getRowId={work => work.work_id}
                  refreshingState={null}
                  fillAvailableWidth
                />
              )
            }}
          </OperationsTabs>
        )
      )}
    </section>
  )
}
