import { useQueryClient } from "@tanstack/react-query"
import { Link, Outlet, useNavigate } from "@tanstack/react-router"
import { useServerFn } from "@tanstack/react-start"
import {
  Archive,
  ArrowRightLeft,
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
import { useCallback, type ReactNode } from "react"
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
  eyebrow,
  title,
  description,
}: {
  eyebrow: string
  title: string
  description: string
}) {
  return (
    <header className="mb-5">
      <p className="mb-1 font-mono text-xs font-medium tracking-widest text-accent uppercase">
        {eyebrow}
      </p>
      <h2 className="text-2xl font-bold tracking-tight sm:text-3xl">{title}</h2>
      <p className="mt-2 text-sm text-muted">{description}</p>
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
  eyebrow,
  icon,
  result,
  loading = false,
  className,
  children,
}: {
  title: string
  eyebrow: string
  icon: ReactNode
  result: PanelResult<unknown> | null
  loading?: boolean
  className?: string
  children: ReactNode
}) {
  return (
    <Card className={cn("gap-0 p-5", className)}>
      <CardHeader className="mb-4 flex grid-cols-none flex-row items-center gap-3 px-0">
        <span className="inline-flex size-9 shrink-0 items-center justify-center rounded-xl bg-accent-soft text-accent">
          {icon}
        </span>
        <div>
          <p className="mb-1 font-mono text-xs font-medium tracking-widest text-accent uppercase">
            {eyebrow}
          </p>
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
  { to: "/operations", label: "導入概況", icon: Gauge, exact: true },
  {
    to: "/operations/completeness",
    label: "資料完整性",
    icon: Grid3x3,
    exact: false,
  },
  {
    to: "/operations/deliveries",
    label: "交付監控",
    icon: Clock3,
    exact: false,
  },
  {
    to: "/operations/quality",
    label: "資料品質",
    icon: ShieldCheck,
    exact: false,
  },
  {
    to: "/operations/corrections",
    label: "修正稽核",
    icon: Archive,
    exact: false,
  },
  {
    to: "/operations/symbol-changes",
    label: "改代號",
    icon: ArrowRightLeft,
    exact: false,
  },
  {
    to: "/operations/raw-payloads",
    label: "原始資料",
    icon: Search,
    exact: false,
  },
  {
    to: "/operations/calendars",
    label: "交易日曆",
    icon: CalendarClock,
    exact: false,
  },
  {
    to: "/operations/credentials",
    label: "API 憑證",
    icon: KeyRound,
    exact: false,
  },
  {
    to: "/operations/users",
    label: "管理者使用者",
    icon: Users,
    exact: false,
    ownerOnly: true,
  },
] as const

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

  return (
    <main className="mx-auto w-full max-w-screen-2xl px-3 py-6 sm:px-5 sm:py-9 sm:pb-16">
      <section className="grid grid-cols-1 items-end gap-6 px-1 pt-3 pb-6 lg:grid-cols-2 lg:gap-12">
        <div>
          <p className="mb-1 font-mono text-xs font-medium tracking-widest text-accent uppercase">
            FinDB Operations / Governed access
          </p>
          <h1 className="my-2.5 text-4xl leading-none tracking-tighter sm:text-5xl">
            資料導入營運台
          </h1>
          <p className="m-0 max-w-2xl text-base text-muted">
            依資料類別檢查導入穩定度、完整性、品質與稽核紀錄。
          </p>
        </div>
        <Card className="flex-col items-stretch justify-between gap-5 p-4 sm:flex-row sm:items-center">
          <div className="grid gap-1">
            <span className="text-xs text-muted">已登入</span>
            <strong className="font-mono">{username}</strong>
            <small className="text-xs text-muted">{role}</small>
          </div>
          <div className="flex flex-col items-stretch gap-2 sm:flex-row">
            <Button
              type="button"
              onClick={() => void refresh()}
              disabled={pending}
            >
              <RefreshCw className={pending ? "animate-spin" : ""} size={17} />
              重新整理
            </Button>
            <Button
              variant="secondary"
              type="button"
              onClick={() => void signOut()}
            >
              <LogOut size={16} />
              登出
            </Button>
          </div>
        </Card>
      </section>

      <div className="grid gap-5 lg:grid-cols-[15rem_minmax(0,1fr)] lg:items-start">
        <aside className="min-w-0 lg:sticky lg:top-21">
          <nav
            className="flex gap-1 overflow-x-auto rounded-xl border border-line bg-surface p-2 shadow-sm lg:flex-col lg:overflow-visible"
            aria-label="營運資料分類"
          >
            {navigation
              .filter(
                item =>
                  !("ownerOnly" in item) ||
                  !item.ownerOnly ||
                  canViewUsers(role)
              )
              .map((item, index) => {
                const Icon = item.icon
                return (
                  <div key={item.to} className="shrink-0">
                    {[0, 4, 6].includes(index) && (
                      <p className="hidden px-3 pt-3 pb-1 text-xs font-medium text-muted lg:block">
                        {index === 0
                          ? "營運監控"
                          : index === 4
                            ? "資料稽核"
                            : "系統管理"}
                      </p>
                    )}
                    <Link
                      to={item.to}
                      activeOptions={{
                        exact: item.exact,
                        includeSearch: false,
                      }}
                      activeProps={{
                        className:
                          "bg-accent-soft text-accent ring-1 ring-accent/20",
                      }}
                      className="inline-flex w-full min-h-10 shrink-0 items-center gap-2 rounded-lg px-3 text-sm font-bold whitespace-nowrap text-muted transition-colors hover:bg-surface-soft hover:text-ink focus-visible:ring-3 focus-visible:ring-accent/20 focus-visible:outline-none"
                    >
                      <Icon className="size-4" aria-hidden="true" />
                      {item.label}
                    </Link>
                  </div>
                )
              })}
          </nav>
        </aside>
        <div className="min-w-0">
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
  if (status === "fresh") return "default" as const
  if (
    status === "not_due" ||
    status === "partial" ||
    status === "pending_complement"
  )
    return "warning" as const
  return "destructive" as const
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
              {feed.complement_at && (
                <span>
                  Twelve Data 預定補缺時間（台北）
                  {formatDate(feed.complement_at)}
                </span>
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
