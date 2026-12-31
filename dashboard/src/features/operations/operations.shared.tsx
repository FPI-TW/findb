import { useQueryClient } from "@tanstack/react-query"
import { Link, Outlet, useNavigate } from "@tanstack/react-router"
import { useServerFn } from "@tanstack/react-start"
import {
  Archive,
  ArrowRightLeft,
  Bell,
  ListChecks,
  Layers,
  CalendarRange,
  PanelLeftClose,
  PanelLeftOpen,
  Menu,
  X,
  UserRound,
  CalendarClock,
  CheckCircle2,
  Clock3,
  Database,
  Gauge,
  Grid3x3,
  KeyRound,
  LogOut,
  RefreshCw,
  Search,
  ShieldCheck,
  TriangleAlert,
  Users,
} from "lucide-react"
import { createPortal } from "react-dom"
import { Dialog, DropdownMenu } from "radix-ui"
import { useState, useEffect, useCallback, type ReactNode } from "react"
import { DatasetLabel } from "../../components/DatasetLabel"
import { ContentSkeleton, QueryStatus } from "../../components/AsyncState"
import { OperationsRefreshProvider } from "../../components/OperationsRefresh"

import { ProtectedQueryScopeProvider } from "../../components/ProtectedQueryScope"
import { Alert, AlertDescription } from "../../components/ui/alert"
import { Badge } from "../../components/ui/badge"
import { Button } from "../../components/ui/button"
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "../../components/ui/card"
import type {
  FreshnessStatus,
  MarketFreshness,
  HkT3,
  PanelResult,
} from "../../lib/admin-api"
import type { AdminRole } from "../../lib/admin-governance-api"
import { canViewUsers } from "../../lib/admin-permissions"
import { logout } from "../../lib/auth.functions"
import { cn } from "../../lib/utils"
import {
  operationsKeys,
  useOperationsDashboardRefresh,
  useOperationsIsFetching,
} from "./operations.queries"
import { type OperationsDashboardState } from "./operations.queries"

export type { OperationsDashboardQuery } from "./operations.queries"

export function formatDate(value: string | null | undefined) {
  if (!value) return "—"
  return new Intl.DateTimeFormat("zh-TW", {
    dateStyle: "medium",
    timeStyle: "short",
    timeZone: "Asia/Taipei",
  }).format(new Date(value))
}

/**
 * Date and time in the browser's own time zone, to the second, with the zone named.
 * Render it only from client-fetched data: the server's zone differs.
 */
export function formatLocalDateTime(value: string | null | undefined) {
  if (!value) return "—"
  return new Intl.DateTimeFormat("zh-TW", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
    timeZoneName: "short",
  }).format(new Date(value))
}

export function formatRelativeDate(value: string | null | undefined) {
  if (!value) return ""
  const differenceSeconds = (new Date(value).getTime() - Date.now()) / 1000
  const absoluteSeconds = Math.abs(differenceSeconds)
  const [amount, unit] =
    absoluteSeconds < 60
      ? [differenceSeconds, "second" as const]
      : absoluteSeconds < 3600
        ? [differenceSeconds / 60, "minute" as const]
        : absoluteSeconds < 86_400
          ? [differenceSeconds / 3600, "hour" as const]
          : [differenceSeconds / 86_400, "day" as const]
  return new Intl.RelativeTimeFormat("zh-TW", { numeric: "auto" }).format(
    Math.round(amount),
    unit
  )
}

export function DateWithRelative({
  value,
}: {
  value: string | null | undefined
}) {
  if (!value) return <>—</>
  return (
    <span title={value}>
      {formatDate(value)}
      <span className="ml-1 text-xs text-muted">
        （{formatRelativeDate(value)}）
      </span>
    </span>
  )
}

export function formatAge(seconds: number | null) {
  if (seconds === null) return "無資料"
  if (seconds < 60) return `${Math.round(seconds)} 秒`
  if (seconds < 3600) return `${Math.round(seconds / 60)} 分鐘`
  return `${Math.round(seconds / 3600)} 小時`
}

export function formatScheduledTime(value: string) {
  const [hour, minute] = value.split(":")
  if (!hour || !minute) return value
  return `${hour.padStart(2, "0")}:${minute.padStart(2, "0")}`
}

/** One feed's own clock: market, local start, timezone and which date it fetches. */
export function describeFeedSchedule(feed: {
  market: string
  scheduled_time: string
  source_timezone: string
  target_date_lag_days: number
}) {
  const target =
    feed.target_date_lag_days > 0
      ? `抓前 ${feed.target_date_lag_days} 日的 ${feed.market} 資料`
      : `抓當日 ${feed.market} 資料`
  return `${feed.market} · 每日 ${formatScheduledTime(feed.scheduled_time)}（${feed.source_timezone}）· ${target}`
}

/** A control's market group: one heading even when its feeds span markets. */
export function marketGroup(markets: readonly string[]) {
  const unique = [...new Set(markets)].sort()
  return unique.length ? unique.join(" / ") : "其他"
}

export function getVisiblePages(currentPage: number, totalPages: number) {
  if (totalPages <= 7) {
    return Array.from({ length: totalPages }, (_, index) => index + 1)
  }
  const pages = new Set([
    1,
    totalPages,
    currentPage - 1,
    currentPage,
    currentPage + 1,
  ])
  return [...pages]
    .filter(page => page >= 1 && page <= totalPages)
    .sort((left, right) => left - right)
}

export function Metric({
  label,
  value,
  detail,
  wide = false,
}: {
  label: string
  value: ReactNode
  detail?: ReactNode
  wide?: boolean
}) {
  return (
    <Card
      className={
        wide
          ? "col-span-2 gap-0 rounded-lg bg-surface-soft p-3 shadow-none"
          : "gap-0 rounded-lg bg-surface-soft p-3 shadow-none"
      }
    >
      <span className="block text-xs text-muted">{label}</span>
      <strong className="my-1 block font-mono text-xl">{value}</strong>
      {detail && <small className="block text-xs text-muted">{detail}</small>}
    </Card>
  )
}

export function PageIntro({
  title,
  description,
}: {
  title: string
  description?: string
}) {
  return (
    <header className="mb-3">
      <h1 className="text-2xl font-semibold tracking-tight">{title}</h1>
      {description && <p className="mt-1 text-sm text-muted">{description}</p>}
    </header>
  )
}

export function LoadingState({ label = "正在載入資料" }: { label?: string }) {
  return <ContentSkeleton label={label} />
}

export function RefreshStatus({
  pending,
  label,
}: {
  pending: boolean
  label: string
}) {
  return (
    <span className="sr-only" role="status">
      {pending ? label : ""}
    </span>
  )
}

export function EmptyState({ children }: { children: ReactNode }) {
  return (
    <Alert
      className="min-h-18 place-content-center"
      variant="success"
      role="status"
    >
      <CheckCircle2 size={18} />
      <AlertDescription>{children}</AlertDescription>
    </Alert>
  )
}

export function Panel({
  title,
  icon,
  result,
  loading = false,
  className,
  children,
}: {
  title: string
  icon: ReactNode
  result: PanelResult<unknown> | null
  loading?: boolean
  className?: string
  children: ReactNode
}) {
  return (
    <Card className={cn("gap-0 p-3 sm:p-4", className)}>
      <CardHeader className="mb-4 flex grid-cols-none flex-row items-center gap-3 px-0">
        <span className="inline-flex size-5 shrink-0 items-center justify-center text-accent">
          {icon}
        </span>
        <div>
          <CardTitle asChild className="text-base tracking-tight">
            <h2>{title}</h2>
          </CardTitle>
        </div>
      </CardHeader>
      <CardContent className="px-0">
        {loading ? (
          <LoadingState />
        ) : result?.ok ? (
          children
        ) : (
          <Alert variant="destructive">
            <TriangleAlert size={18} />
            <AlertDescription>
              {result?.error ?? "暫時無法顯示資料"}
            </AlertDescription>
          </Alert>
        )}
      </CardContent>
    </Card>
  )
}

export function OperationsDashboardStatus({
  state,
}: {
  state: OperationsDashboardState
}) {
  const error =
    state.fatalError || Object.values(state.errors).filter(Boolean).join("；")
  const timestamps = Object.values(state.sourceUpdatedAt).filter(
    value => value > 0
  )
  return (
    <div
      title={Object.entries(state.sourceUpdatedAt)
        .map(
          ([name, value]) =>
            `${name}: ${value ? formatDate(new Date(value).toISOString()) : "尚未成功載入"}`
        )
        .join("\n")}
    >
      <QueryStatus
        hasData={state.panelResults.some(result => result.ok)}
        pending={state.pending}
        error={error || undefined}
        updatedAt={timestamps.length ? Math.min(...timestamps) : 0}
        onRetry={state.retry}
        label="營運資料"
      />
    </div>
  )
}

const navigation = [
  {
    group: "營運監控",
    items: [
      { to: "/operations", label: "營運概況", icon: Gauge },
      { to: "/operations/completeness", label: "資料完整性", icon: Grid3x3 },
      {
        to: "/operations/deliveries",
        tab: "alerts",
        label: "缺漏告警",
        icon: Bell,
      },
      {
        to: "/operations/provider-work",
        label: "供應商佇列",
        icon: ListChecks,
      },
      { to: "/operations/quality", label: "資料品質", icon: ShieldCheck },
    ],
  },
  {
    group: "營運操作",
    items: [
      { to: "/operations/schedulers", label: "排程控制", icon: CalendarClock },
      {
        to: "/operations/deliveries",
        tab: "backfills",
        label: "歷史回補",
        icon: Clock3,
      },
      {
        to: "/operations/deliveries",
        tab: "candidates",
        label: "Universe 名單",
        icon: Layers,
      },
    ],
  },
  {
    group: "資料稽核",
    items: [
      { to: "/operations/corrections", label: "修正稽核", icon: Archive },
      {
        to: "/operations/symbol-changes",
        label: "改代號",
        icon: ArrowRightLeft,
      },
      { to: "/operations/raw-payloads", label: "原始資料", icon: Search },
    ],
  },
  {
    group: "系統管理",
    items: [
      { to: "/operations/calendars", label: "交易日曆", icon: CalendarRange },
      { to: "/operations/credentials", label: "API 憑證", icon: KeyRound },
      { to: "/operations/users", label: "管理者使用者", icon: Users },
    ],
  },
] as const

function OperationsNavigation({
  role,
  compact = false,
  close,
}: {
  role: AdminRole
  compact?: boolean
  close?: () => void
}) {
  return (
    <nav aria-label="營運資料分類" className="divide-y divide-line">
      {navigation.map(({ group, items }) => (
        <section key={group} className="space-y-0.5 py-2">
          <h2
            className={
              compact ? "sr-only" : "px-3 py-1 text-xs font-semibold text-muted"
            }
          >
            {group}
          </h2>
          {items.map(item => {
            if (item.to === "/operations/users" && !canViewUsers(role))
              return null
            if ("tab" in item && item.tab === "backfills" && role === "viewer")
              return null
            const Icon = item.icon
            return (
              <Link
                key={item.label}
                to={item.to}
                search={
                  "tab" in item
                    ? prev => ({
                        ...("tab" in prev ? prev : {}),
                        tab: item.tab,
                        seed: "",
                      })
                    : {}
                }
                activeOptions={{ exact: true, includeSearch: "tab" in item }}
                onClick={close}
                title={item.label}
                aria-label={item.label}
                className={cn(
                  "flex min-h-11 items-center gap-3 rounded-md px-3 text-sm font-medium text-muted hover:bg-surface-soft aria-[current=page]:bg-accent-soft aria-[current=page]:font-semibold aria-[current=page]:text-accent lg:min-h-9",
                  compact && "justify-center"
                )}
              >
                <Icon size={17} aria-hidden />
                {!compact && item.label}
              </Link>
            )
          })}
        </section>
      ))}
    </nav>
  )
}

function OperationsLayoutContent({
  username,
  role,
}: {
  username: string
  role: AdminRole
}) {
  const logoutFn = useServerFn(logout)
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const pending = useOperationsIsFetching()
  const refresh = useOperationsDashboardRefresh()

  async function signOut() {
    await logoutFn()
    queryClient.clear()
    await navigate({ to: "/login" })
  }

  const [compact, setCompact] = useState(false)
  const [open, setOpen] = useState(false)
  const [tools, setTools] = useState<HTMLElement | null>(null)
  useEffect(() => setTools(document.getElementById("operations-tools")), [])
  return (
    <main className="mx-auto w-full max-w-screen-2xl flex-1 px-3 pb-8 sm:px-5">
      {tools &&
        createPortal(
          <>
            <Button
              title="重新整理"
              aria-label="重新整理"
              size="icon-lg"
              variant="ghost"
              onClick={() => void refresh()}
              disabled={pending}
            >
              <RefreshCw
                className={pending ? "motion-safe:animate-spin" : ""}
              />
            </Button>
            <DropdownMenu.Root>
              <DropdownMenu.Trigger asChild>
                <Button
                  variant="ghost"
                  aria-label="帳號選單"
                  className="gap-2 px-2"
                >
                  <UserRound />
                  <span className="hidden max-w-32 truncate md:inline">
                    {username}
                  </span>
                </Button>
              </DropdownMenu.Trigger>
              <DropdownMenu.Portal>
                <DropdownMenu.Content
                  align="end"
                  sideOffset={6}
                  className="z-50 min-w-44 rounded-lg border border-line bg-surface p-1 text-sm shadow-lg"
                >
                  <DropdownMenu.Label className="border-b border-line px-3 py-2">
                    {username} · {role}
                  </DropdownMenu.Label>
                  <DropdownMenu.Item
                    onSelect={() => void signOut()}
                    className="flex cursor-pointer items-center gap-2 rounded-md px-3 py-2 outline-none data-highlighted:bg-accent-soft"
                  >
                    <LogOut size={16} />
                    登出
                  </DropdownMenu.Item>
                </DropdownMenu.Content>
              </DropdownMenu.Portal>
            </DropdownMenu.Root>
          </>,
          tools
        )}
      <div className="flex items-center gap-2 border-b border-line py-2 text-sm lg:hidden">
        <Dialog.Root open={open} onOpenChange={setOpen}>
          <Dialog.Trigger asChild>
            <Button variant="ghost">
              <Menu />
              選單
            </Button>
          </Dialog.Trigger>
          <Dialog.Portal>
            <Dialog.Overlay className="fixed inset-0 z-50 bg-black/40" />
            <Dialog.Content
              aria-describedby={undefined}
              className="fixed inset-y-0 left-0 z-50 w-72 max-w-full overflow-y-auto bg-surface p-3"
            >
              <div className="flex items-center justify-between">
                <Dialog.Title className="font-semibold">營運台</Dialog.Title>
                <Dialog.Close asChild>
                  <Button variant="ghost" aria-label="關閉選單">
                    <X />
                  </Button>
                </Dialog.Close>
              </div>
              <OperationsNavigation role={role} close={() => setOpen(false)} />
            </Dialog.Content>
          </Dialog.Portal>
        </Dialog.Root>
        <Link
          to="/operations"
          activeOptions={{ exact: true }}
          className="rounded-md px-3 py-3 aria-[current=page]:bg-accent-soft aria-[current=page]:text-accent"
        >
          概況
        </Link>
        <Link
          to="/operations/deliveries"
          search={{ tab: "alerts" }}
          className="rounded-md px-3 py-3 aria-[current=page]:bg-accent-soft aria-[current=page]:text-accent"
        >
          缺漏告警
        </Link>
      </div>
      <div
        className={cn(
          "grid grid-cols-1 gap-6 lg:items-start",
          compact
            ? "lg:grid-cols-[4rem_minmax(0,1fr)]"
            : "lg:grid-cols-[13rem_minmax(0,1fr)]"
        )}
      >
        <aside className="sticky top-15 hidden max-h-[calc(100dvh-4rem)] overflow-y-auto border-r border-line py-2 pr-3 lg:block">
          <Button
            className="w-full justify-start"
            variant="ghost"
            size="sm"
            aria-label={compact ? "展開側欄" : "收合側欄"}
            onClick={() => setCompact(!compact)}
          >
            {compact ? (
              <PanelLeftOpen />
            ) : (
              <>
                <PanelLeftClose />
                收合側欄
              </>
            )}
          </Button>
          <OperationsNavigation role={role} compact={compact} />
        </aside>
        <div className="min-w-0 pt-4 lg:pt-6">
          <Outlet />
        </div>
      </div>
    </main>
  )
}

export default function OperationsLayout({
  username,
  role,
}: {
  username: string
  role: AdminRole
}) {
  const navigate = useNavigate()
  const onAuthenticationFailure = useCallback(() => {
    void navigate({
      to: "/login",
      search: { reason: "expired" },
      replace: true,
    })
  }, [navigate])
  return (
    <ProtectedQueryScopeProvider value={`${username}:${role}`}>
      <OperationsRefreshProvider
        onAuthenticationFailure={onAuthenticationFailure}
      >
        <OperationsLayoutContent username={username} role={role} />
      </OperationsRefreshProvider>
    </ProtectedQueryScopeProvider>
  )
}

export const STATUS_LABELS: Record<FreshnessStatus, string> = {
  not_due: "尚未到期",
  fresh: "已更新",
  partial: "部分完成",
  pending_complement: "待補缺",
  late: "延遲",
  failed: "失敗",
  never_received: "從未收到",
}

export function freshnessVariant(status: FreshnessStatus) {
  if (status === "fresh") return "success" as const
  if (
    status === "not_due" ||
    status === "partial" ||
    status === "pending_complement"
  )
    return "secondary" as const
  return "destructive" as const
}

export const t3Labels: Record<string, string> = {
  scheduled: "等待 T+3",
  reports_pending: "等待 HKEX 報表",
  awaiting_dispatch: "等待建立申請",
  queued: "已排隊",
  running: "補缺中",
  settled: "無待補項目",
  temporary: "臨時櫃台，需人工核對",
  identity_changed: "名單、代號或幣別變更",
  no_verified_trade: "缺少官方成交證據",
  discontinuous: "官方行情不連續",
  not_selected: "未納入補缺申請",
  retry_finished: "補缺結束後仍缺",
  ineligible: "不符合 T+3 條件",
}

export function t3Counts(status: HkT3) {
  return `${status.active ? "" : "試算 · "}T+3 待補 ${status.pending_t3_count} · 正式缺漏 ${status.actionable_gap_count}`
}

export function T3Progress({ status }: { status: HkT3 }) {
  return (
    <span className="grid gap-1 text-sm">
      <span className="font-medium tabular-nums">{t3Counts(status)}</span>
      <span className="text-xs text-muted">
        {t3Labels[status.phase] ?? status.phase}
        {status.request_status && ` · ${status.request_status}`}
        {" · 香港時間 "}
        {formatDate(status.retry_at)} 至 {formatDate(status.expires_at)}
      </span>
      {!status.active && (
        <span className="text-xs text-muted">試算期間維持原告警規則</span>
      )}
    </span>
  )
}

export function FeedDetails({ feeds }: { feeds: MarketFreshness["feeds"] }) {
  return (
    <div className="mt-3 grid gap-2">
      {feeds.map(feed => (
        <div
          key={`${feed.dataset_key}:${feed.source}:${feed.schema_id}:${feed.schema_version}`}
          className="grid gap-2 rounded-lg border border-line bg-surface p-3 text-xs md:grid-cols-[minmax(0,1fr)_auto]"
        >
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant={freshnessVariant(feed.status)}>
                {STATUS_LABELS[feed.status]}
              </Badge>
              {feed.hk_t3 ? (
                <T3Progress status={feed.hk_t3} />
              ) : (
                feed.complement_at && (
                  <span>
                    Twelve Data 預定補缺時間（台北）
                    {formatDate(feed.complement_at)}
                  </span>
                )
              )}
              {!feed.runtime_eligible && (
                <Badge variant="secondary">待啟用範圍</Badge>
              )}
              <DatasetLabel datasetKey={feed.dataset_key} copyable />
              <span className="text-muted">
                {feed.source} · {feed.schema_id ?? "schema 未設定"}
                {feed.schema_version ? `.v${feed.schema_version}` : ""}
              </span>
            </div>
            <p className="mt-2 mb-0 text-muted">
              資料日 {feed.latest_successful_data_date ?? "—"} / 預期{" "}
              {feed.expected_data_date ?? "—"} · 成功{" "}
              {feed.success_records ?? "—"} / 總數 {feed.total_records ?? "—"} ·
              policy {feed.policy_outcome ?? "—"}
            </p>
            {feed.schedule && (
              <p className="mt-1 mb-0 text-muted">
                {describeFeedSchedule(feed.schedule)} · 下次{" "}
                <DateWithRelative value={feed.schedule.next_scheduled_at} />
              </p>
            )}
            <p className="mt-1 mb-0 text-muted">
              Provider fetched：
              <DateWithRelative value={feed.last_fetched_at} />
              <span className="mx-1">·</span>
              Normalization completed：
              <DateWithRelative value={feed.last_completed_at} />
            </p>
            {feed.last_failure_code && (
              <p className="mt-1 mb-0 text-danger">
                最後失敗：{feed.last_failure_code}
              </p>
            )}
            {feed.configuration_error && (
              <p className="mt-1 mb-0 text-danger">
                設定錯誤：{feed.configuration_error}
              </p>
            )}
            {feed.activation_blockers.length > 0 && (
              <p className="mt-1 mb-0 text-muted">
                啟用前提：{feed.activation_blockers.join("；")}
              </p>
            )}
          </div>
          <div className="flex items-center justify-end">
            {feed.status !== "fresh" && (
              // Opens the matrix on this feed's expected date, its cell selected.
              <Link
                to="/operations/completeness"
                search={{
                  dataset: feed.dataset_key,
                  provider: feed.source,
                  date: feed.expected_data_date ?? "",
                }}
                className="font-bold text-accent underline-offset-4 hover:underline"
              >
                {feed.open_missing_delivery_alert ? "查看缺漏" : "查看完整性"}
              </Link>
            )}
          </div>
        </div>
      ))}
    </div>
  )
}

export function operationPanelIcon(name: "alert" | "database") {
  return name === "database" ? (
    <Database size={19} />
  ) : (
    <TriangleAlert size={19} />
  )
}

export { operationsKeys }
