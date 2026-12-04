import type { z } from "zod"

import {
  buildAuditSearch,
  correctionsSchema,
  dashboardResponseSchema,
  dqIssuesSchema,
  completenessSchema,
  historicalBackfillItemsSchema,
  historicalBackfillsSchema,
  marketFreshnessSchema,
  missingDeliveriesSchema,
  queueHealthSchema,
  providerWorkSchema,
  rawPayloadSchema,
  rawPayloadsSchema,
  schedulerMutationResponseSchema,
  schedulersResponseSchema,
  type DashboardRequest,
  type RawPayloadDetailRequest,
  historicalBackfillSchema,
  historicalBackfillScopesSchema,
  historicalBackfillPreviewResponseSchema,
  deliveryPlanSummarySchema,
  deliveryResourceResponseSchema,
  universeCandidatesSchema,
  universeDiffSchema,
  universeFeedsSchema,
  universeRefreshSchema,
  type CompletenessRequest,
  type DeliveryResourceRequest,
  type HistoricalBackfillItemsRequest,
  type DeliveryPlanSummaryRequest,
  type SchedulerMutationRequest,
  type UniverseCandidatesRequest,
  type UniverseRefreshRequest,
  type PanelResult,
} from "./admin-api"
import {
  DashboardAuthenticationError,
  assertDashboardAuthentication,
  isDashboardAuthenticationError,
} from "./auth-errors"

type FetchImplementation = typeof fetch
const UPSTREAM_TIMEOUT_MS = 10_000

export async function fetchDeliveryPlanSummaryData(
  request: DeliveryPlanSummaryRequest,
  sessionToken: string,
  baseUrlValue: string | undefined,
  fetchImplementation: FetchImplementation = fetch
) {
  const params = new URLSearchParams({
    gap_page: String(request.gapPage),
    gap_page_size: String(request.gapPageSize),
  })
  for (const status of request.gapStatus) params.append("gap_status", status)
  return fetchTarget(
    safeBaseUrl(baseUrlValue),
    sessionToken,
    `/api/v1/admin/delivery-plans/${encodeURIComponent(request.planId)}/summary?${params}`,
    deliveryPlanSummarySchema,
    fetchImplementation
  )
}

export async function fetchCompletenessData(
  request: CompletenessRequest,
  sessionToken: string,
  baseUrlValue: string | undefined,
  fetchImplementation: FetchImplementation = fetch
) {
  // Stored counts only: the matrix never asks the backend to classify a plan.
  const params = new URLSearchParams({ execution_profile: "full_market" })
  if (request.dateFrom) params.set("date_from", request.dateFrom)
  if (request.dateTo) params.set("date_to", request.dateTo)
  if (request.datasetKey) params.set("dataset_key", request.datasetKey)
  return fetchTarget(
    safeBaseUrl(baseUrlValue),
    sessionToken,
    `/api/v1/admin/completeness?${params}`,
    completenessSchema,
    fetchImplementation
  )
}

export async function fetchHistoricalBackfillItemsData(
  request: HistoricalBackfillItemsRequest,
  sessionToken: string,
  baseUrlValue: string | undefined,
  fetchImplementation: FetchImplementation = fetch
) {
  return fetchTarget(
    safeBaseUrl(baseUrlValue),
    sessionToken,
    `/api/v1/admin/historical-backfills/${encodeURIComponent(request.requestId)}/items?page=${request.page}&page_size=${request.pageSize}`,
    historicalBackfillItemsSchema,
    fetchImplementation
  )
}

export async function fetchUniverseCandidatesData(
  request: UniverseCandidatesRequest,
  sessionToken: string,
  baseUrlValue: string | undefined,
  fetchImplementation: FetchImplementation = fetch
) {
  const params = new URLSearchParams({
    status: "candidate",
    page: String(request.page),
    page_size: String(request.pageSize),
  })
  if (request.datasetKey) params.set("dataset_key", request.datasetKey)
  if (request.provider) params.set("provider", request.provider)
  if (request.effectiveDate) params.set("effective_date", request.effectiveDate)
  return fetchTarget(
    safeBaseUrl(baseUrlValue),
    sessionToken,
    `/api/v1/admin/universes?${params}`,
    universeCandidatesSchema,
    fetchImplementation
  )
}

export async function fetchUniverseDiffData(
  releaseId: string,
  sessionToken: string,
  baseUrlValue: string | undefined,
  fetchImplementation: FetchImplementation = fetch
) {
  return fetchTarget(
    safeBaseUrl(baseUrlValue),
    sessionToken,
    `/api/v1/admin/universes/${releaseId}/diff`,
    universeDiffSchema,
    fetchImplementation
  )
}

export async function fetchUniverseFeedsData(
  sessionToken: string,
  baseUrlValue: string | undefined,
  fetchImplementation: FetchImplementation = fetch
) {
  return fetchTarget(
    safeBaseUrl(baseUrlValue),
    sessionToken,
    "/api/v1/admin/universes/feeds",
    universeFeedsSchema,
    fetchImplementation
  )
}

export async function requestUniverseRefreshData(
  request: UniverseRefreshRequest,
  sessionToken: string,
  baseUrlValue: string | undefined,
  fetchImplementation: FetchImplementation = fetch
) {
  const response = await fetchImplementation(
    new URL("/api/v1/admin/universes/refresh", safeBaseUrl(baseUrlValue)),
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${sessionToken}`,
        Accept: "application/json",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        provider: request.provider,
        dataset_key: request.datasetKey,
        evidence_note: request.note,
      }),
      cache: "no-store",
      signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
    }
  )
  if (!response.ok) {
    await assertDashboardAuthentication(response)
    if (response.status === 409)
      throw new Error("這個資料集已有進行中的手動更新，請等它完成。")
    if (response.status === 404)
      throw new Error("這個資料集不支援手動更新名單。")
    throw new Error(`FinDB API request failed (${response.status})`)
  }
  try {
    return universeRefreshSchema.parse(await response.json())
  } catch {
    throw new Error("FinDB API returned an unexpected response")
  }
}

function isTimeoutError(reason: unknown) {
  return (
    typeof reason === "object" &&
    reason !== null &&
    "name" in reason &&
    reason.name === "TimeoutError"
  )
}

function safeBaseUrl(value: string | undefined) {
  const configured = value?.trim() || "http://localhost:8080"
  const parsed = new URL(configured)
  if (!["http:", "https:"].includes(parsed.protocol)) {
    throw new Error("FinDB API base URL must use HTTP or HTTPS")
  }
  return parsed
}

async function fetchTarget<T extends z.ZodType>(
  baseUrl: URL,
  sessionToken: string,
  path: string,
  schema: T,
  fetchImplementation: FetchImplementation
): Promise<z.output<T>> {
  const url = new URL(path, baseUrl)
  let response: Response
  try {
    response = await fetchImplementation(url, {
      method: "GET",
      headers: {
        Authorization: `Bearer ${sessionToken}`,
        Accept: "application/json",
      },
      cache: "no-store",
      signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
    })
  } catch (reason) {
    if (isTimeoutError(reason)) {
      throw new Error("FinDB API request timed out")
    }
    throw new Error("Unable to reach FinDB API")
  }
  if (!response.ok) {
    await assertDashboardAuthentication(response)
    throw new Error(`FinDB API request failed (${response.status})`)
  }
  try {
    return schema.parse(await response.json())
  } catch {
    throw new Error("FinDB API returned an unexpected response")
  }
}

function settled<T>(result: PromiseSettledResult<T>): PanelResult<T> {
  if (result.status === "fulfilled") return { ok: true, data: result.value }
  const message =
    result.reason instanceof Error
      ? result.reason.message
      : "FinDB API request failed"
  return { ok: false, error: message }
}

export async function fetchDashboardData(
  data: DashboardRequest,
  sessionToken: string,
  baseUrlValue: string | undefined,
  fetchImplementation: FetchImplementation = fetch
) {
  const baseUrl = safeBaseUrl(baseUrlValue)
  const auditSearch = buildAuditSearch(data.audit)
  const issuesSearch = new URLSearchParams({
    resolved: "false",
    page: data.audit.page.toString(),
    page_size: data.audit.pageSize.toString(),
  })
  const fetchedAt = new Date().toISOString()
  if (data.view === "overview") {
    const [freshness, queue, schedulers] = await Promise.allSettled([
      fetchTarget(
        baseUrl,
        sessionToken,
        "/api/v1/admin/market-freshness?execution_profile=full_market",
        marketFreshnessSchema,
        fetchImplementation
      ),
      fetchTarget(
        baseUrl,
        sessionToken,
        "/api/v1/admin/queue/health",
        queueHealthSchema,
        fetchImplementation
      ),
      fetchTarget(
        baseUrl,
        sessionToken,
        "/api/v1/admin/schedulers?execution_profile=full_market",
        schedulersResponseSchema,
        fetchImplementation
      ),
    ])
    assertNoAuthenticationFailure([freshness, queue, schedulers])
    return dashboardResponseSchema.parse({
      view: data.view,
      fetchedAt,
      freshness: settled(freshness),
      queue: settled(queue),
      schedulers: settled(schedulers),
    })
  }
  if (data.view === "quality") {
    const [issues] = await Promise.allSettled([
      fetchTarget(
        baseUrl,
        sessionToken,
        `/api/v1/admin/dq-issues?${issuesSearch.toString()}`,
        dqIssuesSchema,
        fetchImplementation
      ),
    ])
    assertNoAuthenticationFailure([issues])
    return dashboardResponseSchema.parse({
      view: data.view,
      fetchedAt,
      issues: settled(issues),
    })
  }
  if (data.view === "corrections") {
    const [corrections] = await Promise.allSettled([
      fetchTarget(
        baseUrl,
        sessionToken,
        `/api/v1/admin/corrections?page=${data.audit.page}&page_size=${data.audit.pageSize}`,
        correctionsSchema,
        fetchImplementation
      ),
    ])
    assertNoAuthenticationFailure([corrections])
    return dashboardResponseSchema.parse({
      view: data.view,
      fetchedAt,
      corrections: settled(corrections),
    })
  }
  auditSearch.set("include_payload", "false")
  const [rawPayloads] = await Promise.allSettled([
    fetchTarget(
      baseUrl,
      sessionToken,
      `/api/v1/admin/raw-payloads?${auditSearch.toString()}`,
      rawPayloadsSchema,
      fetchImplementation
    ),
  ])
  assertNoAuthenticationFailure([rawPayloads])
  return dashboardResponseSchema.parse({
    view: data.view,
    fetchedAt,
    rawPayloads: settled(rawPayloads),
  })
}

function assertNoAuthenticationFailure(
  results: PromiseSettledResult<unknown>[]
) {
  if (
    results.some(
      result =>
        result.status === "rejected" &&
        isDashboardAuthenticationError(result.reason)
    )
  ) {
    throw new DashboardAuthenticationError()
  }
}

export async function fetchRawPayloadDetailData(
  data: RawPayloadDetailRequest,
  sessionToken: string,
  baseUrlValue: string | undefined,
  fetchImplementation: FetchImplementation = fetch
) {
  return fetchTarget(
    safeBaseUrl(baseUrlValue),
    sessionToken,
    `/api/v1/admin/raw-payloads/by-id/${encodeURIComponent(data.rawPayloadId)}`,
    rawPayloadSchema,
    fetchImplementation
  )
}

function safeSchedulerPath(schedulerKey: string) {
  return `/api/v1/admin/schedulers/${encodeURIComponent(schedulerKey)}`
}

export async function patchSchedulerData(
  data: SchedulerMutationRequest,
  sessionToken: string,
  baseUrlValue: string | undefined,
  fetchImplementation: FetchImplementation = fetch
) {
  const baseUrl = safeBaseUrl(baseUrlValue)
  const url = new URL(safeSchedulerPath(data.schedulerKey), baseUrl)
  let response: Response
  try {
    response = await fetchImplementation(url, {
      method: "PATCH",
      headers: {
        Authorization: `Bearer ${sessionToken}`,
        Accept: "application/json",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        desired_state: data.desiredState,
        expected_revision: data.expectedRevision,
      }),
      cache: "no-store",
      signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
    })
  } catch (reason) {
    if (isTimeoutError(reason)) {
      throw new Error("FinDB API request timed out")
    }
    throw new Error("Unable to reach FinDB API")
  }
  if (!response.ok) {
    await assertDashboardAuthentication(response)
    if (response.status === 409) {
      const payload: unknown = await response.json().catch(() => null)
      if (
        typeof payload === "object" &&
        payload !== null &&
        "detail" in payload &&
        typeof payload.detail === "object" &&
        payload.detail !== null &&
        "code" in payload.detail &&
        payload.detail.code === "scheduler_start_blocked"
      ) {
        throw new Error(
          "全市場啟動條件已變更或尚未完成，請重新整理並確認已發布 baseline 與完整日曆。"
        )
      }
      throw new Error("Scheduler revision is stale; refresh and retry")
    }
    throw new Error(`FinDB API request failed (${response.status})`)
  }
  try {
    return schedulerMutationResponseSchema.parse(await response.json())
  } catch {
    throw new Error("FinDB API returned an unexpected response")
  }
}

async function mutateBackfill<T extends z.ZodType>(
  path: string,
  body: unknown,
  schema: T,
  sessionToken: string,
  baseUrlValue: string | undefined,
  fetchImplementation: FetchImplementation = fetch
): Promise<z.output<T>> {
  const response = await fetchImplementation(
    new URL(path, safeBaseUrl(baseUrlValue)),
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${sessionToken}`,
        Accept: "application/json",
        "Content-Type": "application/json",
      },
      body: JSON.stringify(body),
      cache: "no-store",
      signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
    }
  )
  if (!response.ok) {
    await assertDashboardAuthentication(response)
    throw new Error(`FinDB API request failed (${response.status})`)
  }
  return schema.parse(await response.json())
}

export function createHistoricalBackfillData(
  data: {
    provider: string
    datasetKey: string
    startDate: string
    endDate: string
    requestKey: string
    symbols?: string[] | undefined
    memberScope?: "all" | undefined
    granularity?: "month" | undefined
  },
  sessionToken: string,
  baseUrlValue: string | undefined,
  fetchImplementation: FetchImplementation = fetch
) {
  return mutateBackfill(
    "/api/v1/admin/historical-backfills",
    {
      provider: data.provider,
      dataset_key: data.datasetKey,
      start_date: data.startDate,
      end_date: data.endDate,
      request_key: data.requestKey,
      // Without a list or scope the request keeps its pre-symbol body.
      ...(data.symbols ? { symbols: data.symbols } : {}),
      ...(data.memberScope ? { member_scope: data.memberScope } : {}),
      ...(data.granularity ? { granularity: data.granularity } : {}),
    },
    historicalBackfillSchema,
    sessionToken,
    baseUrlValue,
    fetchImplementation
  )
}

export function cancelHistoricalBackfillData(
  requestId: string,
  sessionToken: string,
  baseUrlValue: string | undefined,
  fetchImplementation: FetchImplementation = fetch
) {
  return mutateBackfill(
    `/api/v1/admin/historical-backfills/${encodeURIComponent(requestId)}/cancel`,
    {},
    historicalBackfillSchema,
    sessionToken,
    baseUrlValue,
    fetchImplementation
  )
}

export function previewHistoricalBackfillData(
  data: {
    provider: string
    datasetKey: string
    startDate: string
    endDate: string
    symbols?: string[] | undefined
    memberScope?: "all" | undefined
    granularity?: "month" | undefined
  },
  sessionToken: string,
  baseUrlValue: string | undefined,
  fetchImplementation: FetchImplementation = fetch
) {
  return mutateBackfill(
    "/api/v1/admin/historical-backfills/preview",
    {
      provider: data.provider,
      dataset_key: data.datasetKey,
      start_date: data.startDate,
      end_date: data.endDate,
      ...(data.symbols ? { symbols: data.symbols } : {}),
      ...(data.memberScope ? { member_scope: data.memberScope } : {}),
      ...(data.granularity ? { granularity: data.granularity } : {}),
    },
    historicalBackfillPreviewResponseSchema,
    sessionToken,
    baseUrlValue,
    fetchImplementation
  )
}

export async function fetchDeliveryResourceData(
  request: DeliveryResourceRequest,
  sessionToken: string,
  baseUrl: string | undefined,
  fetchImplementation: FetchImplementation = fetch
) {
  const { resource, page, pageSize } = request
  const base = safeBaseUrl(baseUrl)
  if (resource === "providerWork")
    return deliveryResourceResponseSchema.parse({
      resource,
      result: await fetchTarget(
        base,
        sessionToken,
        "/api/v1/admin/provider-work",
        providerWorkSchema,
        fetchImplementation
      ),
    })
  if (resource === "alerts")
    return deliveryResourceResponseSchema.parse({
      resource,
      result: await fetchTarget(
        base,
        sessionToken,
        `/api/v1/admin/missing-deliveries?status=open&page=${page}&page_size=${pageSize}&execution_profile=full_market`,
        missingDeliveriesSchema,
        fetchImplementation
      ),
    })
  if (resource === "backfills")
    return deliveryResourceResponseSchema.parse({
      resource,
      result: await fetchTarget(
        base,
        sessionToken,
        // Counts per request; each request's items load when its row opens.
        `/api/v1/admin/historical-backfills?page=${page}&page_size=${pageSize}&include_items=false`,
        historicalBackfillsSchema,
        fetchImplementation
      ),
    })
  return deliveryResourceResponseSchema.parse({
    resource,
    result: await fetchTarget(
      base,
      sessionToken,
      "/api/v1/admin/historical-backfills/scopes",
      historicalBackfillScopesSchema,
      fetchImplementation
    ),
  })
}
