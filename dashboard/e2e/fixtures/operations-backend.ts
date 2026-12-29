// This loopback-only backend is launched exclusively by Playwright. The app
// still uses its normal login, session validation, server functions and CAS.
import {
  DATASET_MARKETS,
  SOURCE_PROVIDER_DATASETS,
  SOURCE_PROVIDERS,
} from "../../src/lib/generated/provider-catalog.ts"
import { createServer } from "node:http"
import {
  historicalBackfillSchema,
  historicalBackfillPreviewResponseSchema,
  type HistoricalBackfill,
  marketFreshnessSchema,
  queueHealthSchema,
  providerWorkSchema,
  schedulerSchema,
  type Scheduler,
  universeFeedsSchema,
  type UniverseRefresh,
  universeRefreshSchema,
} from "../../src/lib/admin-api.ts"
import { adminUserSchema } from "../../src/lib/admin-governance-api.ts"

const timestamp = "2026-10-07T01:00:00Z"
const user = adminUserSchema.parse({
  user_id: "019565d2-f838-7c91-85c1-72d4d7bbbe97",
  username: "owner",
  display_name: "E2E Owner",
  role: "owner",
  is_active: true,
  must_change_password: false,
})

function scheduler(key: string, provider: string, running = false) {
  return schedulerSchema.parse({
    scheduler_key: key,
    execution_profile: "full_market",
    provider,
    dataset_keys: ["tw_equity_eod", "tw_etf_eod"],
    slot_id: "taiwan_market_window",
    scheduled_local_time: "14:30:00",
    timezone: "Asia/Taipei",
    desired_state: running ? "running" : "stopped",
    observed_state: running ? "running" : "stopped",
    revision: 1,
    last_heartbeat_at: timestamp,
    last_cycle_started_at: timestamp,
    last_cycle_completed_at: timestamp,
    last_error: null,
    created_at: timestamp,
    updated_at: timestamp,
    heartbeat_age_seconds: 5,
    start_allowed: true,
    environment: "production",
    admitted_dataset_keys: ["tw_equity_eod"],
    first_start_dates: { tw_equity_eod: "2026-10-06" },
    feed_readiness: [
      {
        dataset_key: "tw_equity_eod",
        ready: true,
        blockers: [],
        first_start_date: null,
      },
      {
        dataset_key: "tw_etf_eod",
        ready: false,
        blockers: ["baseline_missing"],
        first_start_date: null,
      },
    ],
  })
}

let rows: Scheduler[] = []
let mutations: unknown[] = []
let role = "owner"
let reads: Record<string, number> = {}
let rawAudit: Record<string, string> = {}
let plansError = false
let plansHeld = false
let plansWaiting: (() => void)[] = []
let backfills: HistoricalBackfill[] = []
let previews: unknown[] = []
let previewDelay = 0
let authenticationFailurePaths: string[] = []
let overviewFailurePath = ""
let universeRefresh: UniverseRefresh | null = null

const plans = Array.from({ length: 31 }, (_, index) => ({
  plan_id: `0195a000-0000-7000-8000-${String(index).padStart(12, "0")}`,
  execution_profile: "full_market",
  dataset_key: index === 30 ? "old_dataset" : "tw_futures_eod",
  provider: "taifex",
  trade_date: `2026-09-${String(30 - Math.min(index, 29)).padStart(2, "0")}`,
  release_id: `release-${index}`,
  deadline_at: timestamp,
  status: "incomplete",
  parts: [],
  summary: {
    execution_profile: "full_market",
    expected: 5,
    data: 2,
    no_data: 1,
    missing: 1,
    blocked: 1,
    deadline_at: timestamp,
    is_late: true,
    gaps: [
      { member_key: "TX", status: "missing", reason: "pending" },
      { member_key: "MTX", status: "blocked", reason: "quota" },
    ],
  },
}))
// The matrix the Backend would build from these plans' stored counts.
function completeness(params: URLSearchParams) {
  const from = params.get("date_from") || "2026-09-01"
  const to = params.get("date_to") || "2026-09-30"
  const days: string[] = []
  for (
    let day = new Date(`${from}T00:00:00Z`);
    day.toISOString().slice(0, 10) <= to;
    day.setUTCDate(day.getUTCDate() + 1)
  )
    days.push(day.toISOString().slice(0, 10))
  return {
    execution_profile: "full_market",
    date_from: from,
    date_to: to,
    evaluated_at: timestamp,
    rows: ["tw_futures_eod", "old_dataset"].map(dataset_key => ({
      dataset_key,
      provider: "taifex",
      market: "TAIFEX",
      first_start_date: "2026-09-01",
      latest_due_date: "2026-09-30",
      cells: days.map(trade_date => {
        const plan = plans.find(
          item =>
            item.dataset_key === dataset_key && item.trade_date === trade_date
        )
        return plan
          ? {
              trade_date,
              state: "late",
              plan_id: plan.plan_id,
              deadline_at: plan.deadline_at,
              counts: {
                expected: plan.summary.expected,
                data: plan.summary.data,
                no_data: plan.summary.no_data,
                missing: plan.summary.missing,
                blocked: plan.summary.blocked,
                unavailable: 0,
                mapping_gap: 0,
                unlisted_data: 0,
              },
              counts_synced: true,
              open_alert: trade_date === "2026-09-30",
            }
          : {
              trade_date,
              state: "closed",
              plan_id: null,
              deadline_at: null,
              counts: null,
              counts_synced: true,
              open_alert: false,
            }
      }),
    })),
  }
}
function paginated<T>(items: T[], params: URLSearchParams) {
  const page = Number(params.get("page") ?? 1),
    size = Number(params.get("page_size") ?? 25)
  return {
    data: items.slice((page - 1) * size, page * size),
    pagination: {
      page,
      page_size: size,
      total_records: items.length,
      total_pages: Math.ceil(items.length / size),
    },
  }
}
const queue = queueHealthSchema.parse({
  counts: {},
  oldest_queued_at: null,
  oldest_queued_age_seconds: null,
  unpublished_outbox: 0,
  oldest_unpublished_outbox_at: null,
  oldest_unpublished_outbox_age_seconds: null,
  expired_leases: 0,
  retry_exhausted: 0,
  last_worker_heartbeat_at: timestamp,
  worker_heartbeat_age_seconds: 5,
  missing_deliveries: 0,
  oldest_missing_delivery_at: null,
  oldest_missing_delivery_age_seconds: null,
})

function releasePlans() {
  for (const release of plansWaiting.splice(0)) release()
}

createServer(async (request, response) => {
  const url = new URL(request.url!, "http://127.0.0.1")
  const path = url.pathname
  let body = ""
  for await (const chunk of request) body += String(chunk)
  const data = body ? JSON.parse(body) : {}
  function send(payload: unknown, status = 200) {
    response.writeHead(status, { "Content-Type": "application/json" })
    response.end(JSON.stringify(payload))
  }
  if (path === "/health") return send({ ok: true })
  // Fixture controls exist on this test process only, never on the Dashboard.
  if (path === "/fixture/reset") {
    role = data.role ?? "owner"
    mutations = []
    reads = {}
    rawAudit = {}
    plansError = false
    plansHeld = false
    releasePlans()
    backfills = []
    previews = []
    previewDelay = 0
    authenticationFailurePaths = []
    overviewFailurePath = ""
    universeRefresh = null
    rows = [
      scheduler("full_market_finlab_v1", "finlab", true),
      scheduler("full_market_twelve_data_v1", "twelve_data"),
      {
        ...scheduler("full_market_taifex_v1", "taifex"),
        start_allowed: false,
        start_blockers: ["full_market_baseline_missing"],
      },
    ]
    if (data.fullCatalog)
      rows = SOURCE_PROVIDERS.map(provider => ({
        ...scheduler(
          `full_market_${provider}_v1`,
          provider,
          provider !== "taifex"
        ),
        dataset_keys: [...SOURCE_PROVIDER_DATASETS[provider]],
        acquisition_allowed: provider !== "twelve_data",
        acquisition_blockers:
          provider === "twelve_data" ? ["full_market_baseline_missing"] : [],
        last_cycle_completed_at: provider === "finlab" ? null : timestamp,
      }))
    if (data.allBlocked)
      rows = rows.map(row => ({
        ...row,
        desired_state: "stopped",
        observed_state: "stopped",
        start_allowed: false,
        start_blockers: ["full_market_baseline_missing"],
      }))
    return send({ ok: true })
  }
  if (path === "/fixture/state")
    return send({ rows, mutations, reads, previews, backfills, rawAudit })
  if (path === "/fixture/session") {
    if (data.role) role = data.role
    authenticationFailurePaths = data.failurePaths ?? []
    return send({ ok: true })
  }
  if (path === "/fixture/backfill-config") {
    previewDelay = data.previewDelay ?? 0
    return send({ ok: true })
  }
  if (path === "/fixture/overview-config") {
    overviewFailurePath = data.failurePath ?? ""
    return send({ ok: true })
  }
  if (path === "/fixture/delivery-config") {
    plansError = data.error ?? false
    plansHeld = data.hold ?? false
    releasePlans()
    return send({ ok: true })
  }
  if (path === "/fixture/delivery-release") {
    releasePlans()
    return send({ ok: true })
  }
  if (path === "/api/v1/admin/auth/login") {
    if (data.username !== role || data.password !== "fixture-password")
      return send({ detail: "Invalid credentials" }, 401)
    return send({
      access_token: `fixture-${role}`,
      token_type: "bearer",
      expires_at: "2099-01-01T00:00:00Z",
      user: { ...user, username: role, role },
    })
  }
  if (request.headers.authorization !== `Bearer fixture-${role}`)
    return send({ detail: "Unauthorized" }, 401)
  if (path === "/api/v1/admin/auth/me")
    return send({ ...user, username: role, role })
  reads[path] = (reads[path] ?? 0) + 1
  if (authenticationFailurePaths.includes(path))
    return send({ detail: "Session expired upstream" }, 401)
  if (overviewFailurePath === path) return send({ detail: "Unavailable" }, 503)
  if (path === "/api/v1/admin/raw-payloads") {
    rawAudit = Object.fromEntries(url.searchParams)
    return send(paginated([], url.searchParams))
  }
  if (path === "/api/v1/admin/delivery-plans/datasets")
    return send({
      data: ["old_dataset", "tw_futures_eod"],
    })
  if (path === "/api/v1/admin/delivery-plans") {
    // Held reads stay in flight until the test releases them, however slow the host is.
    if (plansHeld)
      await new Promise<void>(resolve => plansWaiting.push(resolve))
    if (plansError) return send({ detail: "Unavailable" }, 503)
    // As the Backend does for summary_only: counts without the gap details.
    const listed =
      url.searchParams.get("summary_only") === "true"
        ? plans.map(plan => ({
            ...plan,
            summary: { ...plan.summary, gaps: [] },
          }))
        : plans
    return send(
      paginated(
        listed.filter(
          plan =>
            (!url.searchParams.get("dataset_key") ||
              plan.dataset_key === url.searchParams.get("dataset_key")) &&
            (!url.searchParams.get("trade_date") ||
              plan.trade_date === url.searchParams.get("trade_date"))
        ),
        url.searchParams
      )
    )
  }
  if (path === "/api/v1/admin/completeness") {
    // Held reads stay in flight until the test releases them, however slow the host is.
    if (plansHeld)
      await new Promise<void>(resolve => plansWaiting.push(resolve))
    if (plansError) return send({ detail: "Unavailable" }, 503)
    return send(completeness(url.searchParams))
  }
  const planSummary =
    /^\/api\/v1\/admin\/delivery-plans\/([^/]+)\/summary$/.exec(path)
  if (planSummary) {
    const plan = plans.find(item => item.plan_id === planSummary[1])
    if (!plan) return send({ detail: "Delivery plan not found" }, 404)
    const wanted = url.searchParams.getAll("gap_status")
    const gaps = plan.summary.gaps.filter(
      gap => !wanted.length || wanted.includes(gap.status)
    )
    return send({ ...plan.summary, gaps, gaps_total: gaps.length })
  }
  if (path === "/api/v1/admin/missing-deliveries")
    return send(
      paginated(
        [
          {
            alert_id: "019565d2-f838-7c91-85c1-72d4d7bbbe97",
            dataset_key: "tw_equity_eod",
            source: "finlab",
            schema_id: "market_eod",
            schema_version: 1,
            expected_data_date: "2026-10-07",
            status: "open",
            first_detected_at: timestamp,
            last_detected_at: timestamp,
            resolved_at: null,
          },
        ].flatMap(alert => [
          alert,
          {
            ...alert,
            alert_id: "019565d2-f838-7c91-85c1-72d4d7bbbe98",
            expected_data_date: "2026-10-06",
          },
        ]),
        url.searchParams
      )
    )
  if (
    path === "/api/v1/admin/historical-backfills/preview" &&
    request.method === "POST"
  ) {
    if (role === "viewer")
      return send({ detail: "Insufficient admin role" }, 403)
    previews.push(data)
    const days = []
    for (
      let date = new Date(`${data.start_date}T00:00:00Z`);
      date.toISOString().slice(0, 10) <= data.end_date;
      date.setUTCDate(date.getUTCDate() + 1)
    ) {
      days.push({
        trade_date: date.toISOString().slice(0, 10),
        valid: true,
        reason: null,
      })
    }
    const result = historicalBackfillPreviewResponseSchema.parse({
      provider: data.provider,
      dataset_key: data.dataset_key,
      market: "TW",
      scope_valid: true,
      scope_reason: null,
      days,
    })
    if (previewDelay)
      await new Promise(resolve => setTimeout(resolve, previewDelay))
    return send(result)
  }
  const backfillItems =
    /^\/api\/v1\/admin\/historical-backfills\/([^/]+)\/items$/.exec(path)
  if (backfillItems) {
    const row = backfills.find(item => item.request_id === backfillItems[1])
    return row
      ? send(paginated(row.items, url.searchParams))
      : send({ detail: "Historical backfill request not found" }, 404)
  }
  if (path === "/api/v1/admin/historical-backfills") {
    if (request.method === "GET") {
      const page = paginated(backfills, url.searchParams)
      // As the Backend does: counts per status always, items only when asked.
      const withItems = url.searchParams.get("include_items") !== "false"
      return send({
        ...page,
        data: page.data.map(row => ({
          ...row,
          items: withItems ? row.items : [],
          item_counts: row.items.reduce<Record<string, number>>(
            (counts, item) => ({
              ...counts,
              [item.status]: (counts[item.status] ?? 0) + 1,
            }),
            {}
          ),
        })),
      })
    }
    if (request.method !== "POST")
      return send({ detail: "Method not allowed" }, 405)
    if (role === "viewer")
      return send({ detail: "Insufficient admin role" }, 403)
    const row = historicalBackfillSchema.parse({
      ...data,
      request_id: "019565d2-f838-7c91-85c1-72d4d7bbbea0",
      market: "TW",
      status: "queued",
      created_by: role,
      cancelled_by: null,
      cancelled_at: null,
      started_at: null,
      completed_at: null,
      failure_code: null,
      failure_message: null,
      created_at: timestamp,
      updated_at: timestamp,
      items: [
        {
          item_id: "019565d2-f838-7c91-85c1-72d4d7bbbea1",
          trade_date: data.start_date,
          status: "queued",
          run_id: null,
          failure_code: null,
          failure_message: null,
        },
      ],
    })
    mutations.push({ path, ...data })
    backfills.unshift(row)
    return send(row)
  }
  if (path === "/api/v1/admin/historical-backfills/scopes")
    return send({
      data: [
        {
          provider: "fmp",
          dataset_key: "us_equity_fmp_eod",
          market: "US",
          executable: true,
        },
        {
          provider: "fmp",
          dataset_key: "us_index_eod",
          market: "US",
          executable: true,
        },
        {
          provider: "finlab",
          dataset_key: "tw_equity_eod",
          market: "TW",
          executable: true,
        },
      ],
    })
  if (path === "/api/v1/admin/universes")
    return send(paginated([], url.searchParams))
  if (path === "/api/v1/admin/universes/feeds")
    return send(
      universeFeedsSchema.parse({
        data: [
          {
            provider: "finlab",
            dataset_key: "tw_etf_eod",
            published: null,
            candidate: null,
            refresh: universeRefresh,
          },
        ],
      })
    )
  if (path === "/api/v1/admin/universes/refresh") {
    if (request.method !== "POST")
      return send({ detail: "Method not allowed" }, 405)
    if (role !== "owner")
      return send({ detail: "Insufficient admin role" }, 403)
    if (universeRefresh)
      return send({ detail: "A manual universe refresh is in progress" }, 409)
    universeRefresh = universeRefreshSchema.parse({
      work_id: "019565d2-f838-7c91-85c1-72d4d7bbbeb0",
      provider: data.provider,
      dataset_key: data.dataset_key,
      state: "queued",
      requested_by: "E2E Owner",
      requested_at: timestamp,
      note: data.evidence_note,
      completed_at: null,
      failure_code: null,
    })
    mutations.push({ path, ...data })
    return send(universeRefresh, 202)
  }
  if (path === "/api/v1/admin/schedulers")
    return send({
      success: true,
      data: rows.filter(
        row =>
          !url.searchParams.get("execution_profile") ||
          row.execution_profile === url.searchParams.get("execution_profile")
      ),
    })
  if (path === "/api/v1/admin/market-freshness")
    return send(
      marketFreshnessSchema.parse({
        success: true,
        data: rows.map(row => {
          const date = "2026-10-06"
          const feeds = row.dataset_keys.map(dataset_key => {
            const late = dataset_key === "hk_equity_official_eod"
            return {
              dataset_key,
              source: row.provider,
              schema_id: null,
              schema_version: null,
              expected_data_date: date,
              latest_successful_data_date: date,
              last_fetched_at: timestamp,
              last_completed_at: timestamp,
              last_run_id: null,
              total_records: 100,
              success_records: late ? 95 : 100,
              failed_records: 0,
              policy_outcome: null,
              open_missing_delivery_alert: late,
              last_failure_code: null,
              configuration_error: null,
              status: late ? "late" : "fresh",
            }
          })
          const late = feeds.filter(
            feed => feed.open_missing_delivery_alert
          ).length
          return {
            ...row,
            market: DATASET_MARKETS[row.dataset_keys[0]!] ?? "TW",
            configuration_status: "ready",
            configuration_errors: [],
            monitor_kind: "full_market",
            activation_state: "activated",
            status: late ? "late" : "fresh",
            expected_data_date: date,
            coverage_data_date: date,
            last_fetched_at: timestamp,
            last_successful_update_at: timestamp,
            last_complete_at: timestamp,
            next_scheduled_at: null,
            feed_count: feeds.length,
            fresh_feed_count: feeds.length - late,
            late_feed_count: late,
            feeds,
          }
        }),
      })
    )
  if (path === "/api/v1/admin/queue/health") return send(queue)
  if (path === "/api/v1/admin/provider-work" && request.method === "GET")
    return send(
      providerWorkSchema.parse({
        data: [
          {
            work_id: "019565d2-f838-7c91-85c1-72d4d7bbbe11",
            provider: "finlab",
            dataset_key: "tw_equity_eod",
            kind: "daily",
            stable_key: "daily:full_market:tw_equity_eod:2026-10-06",
            trade_date: "2026-10-06",
            execution_profile: "full_market",
            state: "running",
            queue_order: 10,
            drain_only: false,
            position: null,
            active: true,
            attempt_number: 1,
            not_before: timestamp,
            started_at: "2026-10-07T01:05:00Z",
            heartbeat_at: timestamp,
            wait_reason: null,
          },
          {
            work_id: "019565d2-f838-7c91-85c1-72d4d7bbbe12",
            provider: "finlab",
            dataset_key: "tw_equity_eod",
            kind: "historical",
            stable_key: "historical:fixture",
            trade_date: "2026-10-05",
            execution_profile: null,
            state: "queued",
            queue_order: 11,
            drain_only: true,
            position: null,
            active: false,
            attempt_number: 2,
            not_before: "2099-10-19T01:00:00Z",
            heartbeat_at: null,
            wait_reason: "not_before",
          },
          {
            work_id: "019565d2-f838-7c91-85c1-72d4d7bbbe13",
            provider: "finlab",
            dataset_key: "tw_equity_eod",
            kind: "historical",
            stable_key: "historical:following-fixture",
            trade_date: "2026-10-04",
            execution_profile: null,
            state: "queued",
            queue_order: 12,
            drain_only: false,
            position: 1,
            active: false,
            attempt_number: 1,
            not_before: timestamp,
            heartbeat_at: null,
            wait_reason: "provider_active",
          },
        ],
      })
    )
  if (
    request.method === "PATCH" &&
    path.startsWith("/api/v1/admin/schedulers/")
  ) {
    if (role !== "owner") return send({ detail: "Forbidden" }, 403)
    const key = decodeURIComponent(path.split("/").at(-1)!)
    const row = rows.find(row => row.scheduler_key === key)
    if (!row) return send({ detail: "Not found" }, 404)
    if (row.revision !== data.expected_revision)
      return send({ detail: "Stale revision" }, 409)
    if (data.desired_state === "running" && !row.start_allowed)
      return send({ detail: { code: "scheduler_start_blocked" } }, 409)
    mutations.push({ scheduler_key: key, ...data })
    row.desired_state = data.desired_state
    row.revision += 1
    return send({ success: true, data: row })
  }
  return send({ detail: `Unexpected fixture request: ${path}` }, 404)
}).listen(18081, "127.0.0.1")
